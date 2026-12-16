"""The age join and its callers.

The editor's join (`ages.join_ranges`, called only from
`age_filter.check_age_payload`), the strict `ages.validate_ranges` it leaves
alone, the callers that still refuse an overlapping reading, the offered
presets and the Pedi-yes reading in search (`PEDI_YES_TOP`).
Every name here is synthetic."""
import hashlib
import json
from pathlib import Path
from types import SimpleNamespace

import pytest

from app import age_filter, ages
from app.models import AgeRange, Status

from ._age_helpers import ADULT, AGE18, CHILD, STEWARD, code, office, rng, tag


def _items(*pairs, tag_id=None):
    return [{"min_age_months": m, "under_age_months": u, "tag_id": tag_id} for m, u in pairs]


def _rows(db, o):
    db.expire_all()
    return sorted(
        ((r.min_age_months, r.under_age_months, r.tag_id)
         for r in db.query(AgeRange).filter(AgeRange.office_id == o.id)),
        key=lambda t: (t[2] or 0, t[0], t[1] is None, t[1] or 0))


# ---------------------------------------------------------------------------
# join_ranges, and validate_ranges unchanged
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("pairs, joined", [
    # Children under 18 + Adults 18 and over: they touch at 18 -> All ages.
    ([(0, 216), (216, None)], [(0, None, None)]),
    # A stored Birth through 18 + Adults 18 and over -> All ages.
    ([(0, 228), (216, None)], [(0, None, None)]),
    # Order does not matter.
    ([(216, None), (0, 216)], [(0, None, None)]),
    # A gap (age 18 is in neither) stays two ranges.
    ([(0, 216), (228, None)], [(0, 216, None), (228, None, None)]),
    # All ages absorbs the rest of its set.
    ([(0, None), (36, 72), (780, None)], [(0, None, None)]),
    # Birth through 21 + Adults 18 and over -> All ages.
    ([(0, 264), (216, None)], [(0, None, None)]),
    # Overlap with a closed end keeps the greater end.
    ([(0, 120), (60, 216)], [(0, 216, None)]),
    # A range inside another disappears into it.
    ([(0, 216), (60, 120)], [(0, 216, None)]),
    # The same range twice is one range.
    ([(0, 216), (0, 216)], [(0, 216, None)]),
])
def test_join_ranges_joins_touch_and_overlap_inside_one_set(pairs, joined):
    assert ages.join_ranges(_items(*pairs)) == joined


# One join case list shared with the web app, which keeps a byte-equal copy;
# both tests pin the same sha256, so an edit to one copy fails here until
# the other is copied too.
JOIN_CASES_PATH = Path(__file__).parent / "fixtures" / "age_join_cases.json"
JOIN_CASES_SHA256 = "e98b061262a3bfb829c2658a0baaea0463ff777e0c4df7f2bb19eca65eda1384"
JOIN_CASES = json.loads(JOIN_CASES_PATH.read_text(encoding="utf-8"))["cases"]


def test_the_shared_join_cases_are_the_pinned_copy():
    assert hashlib.sha256(JOIN_CASES_PATH.read_bytes()).hexdigest() == JOIN_CASES_SHA256
    assert len(JOIN_CASES) >= 20


@pytest.mark.parametrize("case", JOIN_CASES, ids=[c["name"] for c in JOIN_CASES])
def test_join_ranges_matches_the_shared_cases(case):
    items = [{"min_age_months": m, "under_age_months": u, "tag_id": t} for m, u, t in case["in"]]
    if "refuses" in case:
        with pytest.raises(ages.AgeRangeValidationError) as refused:
            ages.join_ranges(items)
        assert str(refused.value) == case["refuses"]
        return
    joined = ages.join_ranges(items)
    assert [list(t) for t in joined] == case["out"]
    if case["strict_after_join"] == "ok":
        assert ages.validate_ranges(
            [{"min_age_months": m, "under_age_months": u, "tag_id": t} for m, u, t in joined]) == joined
    else:
        with pytest.raises(ages.AgeRangeValidationError) as strict:
            ages.validate_ranges([{"min_age_months": m, "under_age_months": u, "tag_id": t} for m, u, t in joined])
        assert str(strict.value) == case["strict_after_join"]


def test_join_ranges_never_joins_a_program_with_the_office_wide_set():
    items = _items((0, 216)) + _items((216, None), tag_id=7)
    assert sorted(ages.join_ranges(items), key=lambda t: t[2] or 0) == [(0, 216, None), (216, None, 7)]
    # Inside one program the same join applies.
    assert ages.join_ranges(_items((0, 216), (216, None), tag_id=7)) == [(0, None, 7)]


def test_join_ranges_only_shrinks_and_keeps_validate_ranges_bound_refusals():
    five = _items((0, 36), (36, 72), (72, 144), (144, 216), (216, None))
    assert ages.join_ranges(five) == [(0, None, None)]
    for bad, sentence in (
        ([{"min_age_months": 0, "under_age_months": 37}], "Use years from age 2 up."),
        ([{"min_age_months": "5", "under_age_months": None}], "The starting age must be a whole number."),
        (["0-216"], "Each age range must be an object."),
        ("0-216", "Ages must be a list."),
    ):
        with pytest.raises(ages.AgeRangeValidationError) as strict:
            ages.validate_ranges(bad)
        with pytest.raises(ages.AgeRangeValidationError) as joined:
            ages.join_ranges(bad)
        assert str(joined.value) == str(strict.value) == sentence


def test_validate_ranges_is_still_strict_on_the_same_inputs():
    """The pairs the join accepts are still refused by the strict check
    (`validate_ranges` keeps its behavior)."""
    with pytest.raises(ages.AgeRangeValidationError, match="This overlaps Adults 18 and over. Change one of them."):
        ages.validate_ranges(_items((0, 228), (216, None)))
    with pytest.raises(ages.AgeRangeValidationError, match="This overlaps"):
        ages.validate_ranges(_items((0, 216), (0, 216)))
    # All ages sharing a set is still refused (it overlaps everything after it).
    with pytest.raises(ages.AgeRangeValidationError, match="This overlaps Adults 65 and over."):
        ages.validate_ranges(_items((0, None), (780, None)))
    with pytest.raises(ages.AgeRangeValidationError, match="At most 4 ranges are allowed."):
        ages.validate_ranges(_items((0, 36), (36, 72), (72, 144), (144, 216), (216, None)))
    # Touching is still stored as two ranges by the strict check itself.
    assert ages.validate_ranges(_items((0, 216), (216, None))) == [(0, 216, None), (216, None, None)]


# ---------------------------------------------------------------------------
# Joining on the editor's save path
# ---------------------------------------------------------------------------

def _patch(client, o, items):
    return client.patch(f"/offices/{o.id}", json={"age_ranges": items}, headers=STEWARD)


def test_a_stored_birth_through_18_office_gains_adults_as_all_ages(client, db_session, seeded):
    o = office(db_session, seeded["org"], "Synthetic Ticket Office", pedi=Status.accepted)
    rng(db_session, o, 0, 228, origin="clinic_pedi_mark")
    db_session.commit()
    resp = _patch(client, o, _items((0, 228), (216, None)))
    assert resp.status_code == 200, resp.text
    assert _rows(db_session, o) == [(0, None, None)]


def test_children_under_18_plus_adults_18_and_over_saves_one_all_ages_row(client, db_session, seeded):
    o = office(db_session, seeded["org"], "Synthetic Broad Office")
    db_session.commit()
    resp = _patch(client, o, _items((0, 216), (216, None)))
    assert resp.status_code == 200, resp.text
    assert _rows(db_session, o) == [(0, None, None)]
    assert ages.format_age_range(0, None) == "All ages"


def test_a_gap_stays_two_rows_and_a_program_does_not_join(client, db_session, seeded):
    org = seeded["org"]
    gap = office(db_session, org, "Synthetic Gap Office")
    prog = office(db_session, org, "Synthetic Program Office")
    t = tag(db_session, org, "Synthetic Adult Program")
    db_session.commit()
    assert _patch(client, gap, _items((0, 216), (228, None))).status_code == 200
    assert _rows(db_session, gap) == [(0, 216, None), (228, None, None)]
    both = _items((0, 216)) + _items((216, None), tag_id=t.id)
    assert _patch(client, prog, both).status_code == 200
    assert _rows(db_session, prog) == [(0, 216, None), (216, None, t.id)]


def test_five_that_join_to_four_save_and_five_that_do_not_refuse(client, db_session, seeded):
    org = seeded["org"]
    o = office(db_session, org, "Synthetic Five Office")
    db_session.commit()
    five_to_four = _items((0, 12), (12, 24), (36, 60), (72, 96), (120, None))
    resp = _patch(client, o, five_to_four)
    assert resp.status_code == 200, resp.text
    assert _rows(db_session, o) == [(0, 24, None), (36, 60, None), (72, 96, None), (120, None, None)]
    five = _items((0, 12), (24, 36), (48, 60), (72, 84), (96, None))
    resp = _patch(client, o, five)
    assert resp.status_code == 400
    assert resp.json()["detail"] == "At most 4 ranges are allowed."


def test_check_age_payload_joins_then_validates(db_session, seeded):
    got = age_filter.check_age_payload(
        db_session, seeded["org"].id, {"age_ranges": _items((216, None), (0, 216))})
    assert got.triples == [(0, None, None)]


# ---------------------------------------------------------------------------
# The offered presets; (0, 228) stays legal
# ---------------------------------------------------------------------------

def test_birth_through_18_is_not_offered_and_0_228_stays_legal(client, db_session, seeded):
    assert "birth_through_18" not in age_filter.PRESETS_PEDIATRIC
    assert "birth_through_18" not in age_filter.PRESETS_OTHER
    assert "birth_through_18" not in age_filter.PRESET_RANGES
    for kind in (None, "ages_pedi_no_mark", "ages_pediatric_no_ages", "ages_seeded_from_pedi"):
        for specialty in ("Pediatric Cardiology", "Cardiology"):
            assert "birth_through_18" not in age_filter.presets_for(specialty, kind)
    assert age_filter.PRESETS_PEDIATRIC == [
        "children_under_18", "birth_through_21", "all_ages", "adults_18_and_over", "adults_65_and_over"]
    assert age_filter.PRESETS_OTHER == [
        "all_ages", "adults_18_and_over", "adults_65_and_over", "children_under_18", "birth_through_21"]
    assert age_filter.PRESET_RANGES["children_under_18"] == (0, 216)
    assert age_filter.PRESET_RANGES["adults_18_and_over"] == (216, None)
    assert age_filter.PRESET_RANGES["birth_through_21"] == (0, 264)

    assert ages.validate_ranges(_items((0, 228))) == [(0, 228, None)]
    assert ages.format_age_range(0, 228) == "Birth through 18"
    assert ages.format_age_range(0, 216) == "Children under 18"
    o = office(db_session, seeded["org"], "Synthetic Custom Through 18")
    db_session.commit()
    resp = _patch(client, o, _items((0, 228)))
    assert resp.status_code == 200, resp.text
    assert _rows(db_session, o) == [(0, 228, None)]


# ---------------------------------------------------------------------------
# PEDI_YES_TOP is 216
# ---------------------------------------------------------------------------

def test_pedi_yes_top_is_216_in_search(client, db_session, seeded):
    assert age_filter.PEDI_YES_TOP == 216
    org = seeded["org"]
    mark_only = office(db_session, org, "Synthetic Mark Only Pedi Yes", pedi=Status.accepted)
    marked_no = office(db_session, org, "Synthetic Mark Only Pedi No", pedi=Status.declined)
    db_session.commit()
    # Exact age 18 (from-months 216): not likely; shown as not recorded.
    assert code(client, AGE18, mark_only.id) == "N"
    # Exact age 17 (from-months 204) is still likely.
    assert code(client, {"age_from_months": "204", "age_under_months": "216"}, mark_only.id) == "L"
    # The child chip (from-months 0) is still likely.
    assert code(client, CHILD, mark_only.id) == "L"
    # The adult chip never uses the Pedi-yes mark.
    assert code(client, ADULT, mark_only.id) == "N"
    # Pedi no at 18 is unchanged: likely.
    assert code(client, AGE18, marked_no.id) == "L"


# ---------------------------------------------------------------------------
# "week" still reads as nothing
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("text", ["Ages 6 weeks and up.", "We see babies from 12 weeks to 17 years."])
def test_a_phrase_with_week_still_parses_to_none(text):
    assert ages.parse_age_phrase(text) is None
