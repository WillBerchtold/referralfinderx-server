"""tools/geo_before_after.py: classing, comparison, summary, URL guard (no network)."""
import json
from collections import Counter

import pytest

import geo_before_after as g


def test_hash_and_canonical_are_stable():
    assert g.value_hash("Columbus") == g.value_hash("Columbus")
    assert g.value_hash("Columbus") != g.value_hash("columbus")
    assert g.canonical({"b": 1, "a": [2]}) == '{"a":[2],"b":1}\n'


def test_compare_added_removed():
    assert g.compare([1, 2, 3], [2, 3, 4]) == ([4], [1])
    assert g.compare([], []) == ([], [])


V = {"town_geoids": {"3904918000"}, "county_ids": {"39049"}, "states": {"OH"}, "split": False,
     "folded": "columbus", "trimmed": False}


def test_village_when_added_office_place_belongs_to_the_town():
    assert g.classify("added", {"town_id": 5, "place_geoid": "3904918000"}, V) == "village"


def test_added_without_reason_is_other():
    assert g.classify("added", {"town_id": 5, "place_geoid": None}, V) == "other"


def test_wrong_state_on_removed_office_in_other_state():
    # A filed office carries its town's geoid (an unplaced town row is `unresolved`).
    assert g.classify("removed", {"town_id": 9, "town_geoid": "0900100000", "town_state": "CT"}, V) == "wrong_state"


def test_removed_same_state_is_other():
    assert g.classify("removed", {"town_id": 9, "town_geoid": "3904918000", "town_state": "OH"}, V) == "other"


def test_unresolved_when_removed_office_has_no_town():
    assert g.classify("removed", {"town_id": None}, V) == "unresolved"


def test_split_value():
    s = {"town_geoids": {"1"}, "states": {"OH"}, "split": True}
    assert g.classify("removed", {"town_id": 1, "town_geoid": "1", "town_state": "OH"}, s) == "split"
    assert g.classify("added", {"town_id": 1, "place_geoid": None}, s) == "split"


def test_diff_rows_and_summary_have_no_text():
    ctx = {1: {"town_id": None}, 4: {"town_id": 2, "place_geoid": "3904918000"}}
    rows = g.diff_rows("org-1", "h", [1, 2], [2, 4], ctx, V)
    assert rows == [["org-1", "h", 4, "added", "village"],
                    ["org-1", "h", 1, "removed", "unresolved"]]
    md = g.summarize({"org-1-xyz": {"values": 3, "equal": 2,
                                    "classes": Counter(village=1, unresolved=1)}})
    # Every class has a column.
    assert "| org | values | equal | village | wrong_state | split | unresolved | trimmed | county_fixed | " \
           "respelled | refiled | label_outside_county | other |" in md
    assert "| org-1-xy | 3 | 2 | 1 | 0 | 0 | 1 | 0 | 0 | 0 | 0 | 0 | 0 |" in md
    assert "other total: 0" in md


def test_url_guard():
    g.check_local_url("postgresql://postgres@127.0.0.1:54317/rfx_geo_p_before")
    for bad in ("postgresql://u@db.example.com/rfx_geo_x",
                "postgresql://postgres@127.0.0.1:54317/postgres"):
        with pytest.raises(SystemExit):
            g.check_local_url(bad)


def test_run_after_refuses_tampered_before(tmp_path):
    (tmp_path / "o.json").write_text(json.dumps({"org_id": "o", "values": {}}))
    (tmp_path / "manifest.json").write_text(json.dumps({"files": {"o.json": "0" * 64}}))
    with pytest.raises(SystemExit):
        g.run_after(None, tmp_path, tmp_path / "out", lambda *a: [])


# --- the five newer classes; `other` is what is left ---


def test_unresolved_when_removed_office_town_row_has_no_geoid():
    assert g.classify("removed", {"town_id": 9, "town_geoid": None, "town_state": None}, V) == "unresolved"


def test_trimmed_when_a_value_with_outer_spaces_finds_more():
    t = {**V, "trimmed": True}
    assert g.classify("added", {"town_id": 5, "town_geoid": "3904918000", "location": "columbus"}, t) == "trimmed"


def test_county_fixed_when_the_town_lies_in_the_county_and_the_old_region_said_otherwise():
    o = {"town_id": 5, "town_geoid": "3904900000", "county_id": "39049", "region": "Elsewhere"}
    assert g.classify("added", o, V) == "county_fixed"
    assert g.classify("added", {**o, "region": " COLUMBUS"}, V) == "other"
    assert g.classify("added", {**o, "county_id": "39041"}, V) == "other"


def test_refiled_when_filed_to_the_town_and_its_text_named_another_place():
    o = {"town_id": 5, "town_geoid": "3904918000", "location": "Clintonville"}
    assert g.classify("added", o, V) == "refiled"
    assert g.classify("added", {**o, "location": ""}, V) == "other"
    assert g.classify("added", {**o, "town_geoid": "3904900000"}, V) == "other"


def test_respelled_when_the_catch_up_rewrote_the_matching_text():
    o = {"town_id": 9, "town_geoid": "3904918000", "town_state": "OH", "location": "Columbus City",
         "old_location": "columbus"}
    assert g.classify("removed", o, V) == "respelled"
    assert g.classify("removed", {**o, "old_location": None}, V) == "other"      # untouched copy not given
    assert g.classify("removed", {**o, "location": "Columbus"}, V) == "other"     # text not rewritten


def test_summary_lists_every_class():
    md = g.summarize({"o": {"values": 0, "equal": 0, "classes": Counter()}})
    for c in g.CLASSES:
        assert f" {c} |" in md


def test_respelled_when_an_added_office_had_its_text_rewritten():
    o = {"town_id": 5, "town_geoid": "3904918000", "location": "Columbus", "old_location": "Columbus  "}
    assert g.classify("added", o, V) == "respelled"
    assert g.classify("added", {**o, "old_location": "Columbus"}, V) == "other"


def test_label_outside_county_when_the_offices_own_region_named_a_county_its_town_is_not_in():
    """The office's old region text named the county (or area) the value maps to; the reference puts its town in
    another county. The label was wrong; the office now sits under its real county."""
    value = {**V, "folded": "norfolk (ma)", "town_geoids": set(), "county_ids": {"25021"}, "area_ids": {"7"},
             "states": set()}
    o = {"town_id": 9, "town_geoid": "2502507000", "town_state": "MA", "county_id": "25025",
         "location": "Boston", "region": "Norfolk (MA)", "old_location": "Boston", "old_region": "Norfolk (MA)"}
    assert g.classify("removed", o, value) == "label_outside_county"
    # Only an area: still the label's error when the town's county is not the value's.
    assert g.classify("removed", o, {**value, "county_ids": set()}) == "label_outside_county"
    # The town inside that county, or a region text that did not name it: not this class.
    assert g.classify("removed", {**o, "county_id": "25021"}, value) == "other"
    assert g.classify("removed", {**o, "old_region": "Suffolk"}, value) == "other"
    # A value that maps to a town only is never this class.
    assert g.classify("removed", o, {**value, "county_ids": set(), "area_ids": set()}) == "other"
