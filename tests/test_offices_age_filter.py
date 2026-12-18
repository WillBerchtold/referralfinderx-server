"""The age filter on /offices and /offices/groups.
Every name is synthetic."""
import re
from pathlib import Path

import pytest

from app import age_filter
from app.models import Organization, Role, Status, User
from app.routers import offices as offices_router

from ._age_helpers import (
    ADULT,
    AGE2,
    AGE3,
    AGE7,
    AGE18,
    AGE90,
    CHILD,
    STAFF,
    STEWARD,
    code,
    forge,
    link,
    listing,
    office,
    person,
    rng,
    tag,
    tiers,
)
from .conftest import auth_headers

TOUCHED_BOTH = ("age_ranges", "age_ranges_office_wide")


# ---------------------------------------------------------------------------
# The tier matrix, every cell, on SQLite
# ---------------------------------------------------------------------------

@pytest.fixture()
def matrix(db_session, seeded):
    """One tenant office per matrix row. `rows[n]` is row n's office."""
    db, org = db_session, seeded["org"]
    cf = tag(db, org, "Child and Family")
    ao = tag(db, org, "Adult Outpatient")
    iop = tag(db, org, "Adolescent IOP")
    under3 = tag(db, org, "Early Steps")
    rows = {}

    rows["1u"] = office(db, org, "M01 unknown")
    rows["1n"] = office(db, org, "M01 null", pedi=None)
    rows[2] = office(db, org, "M02", pedi=Status.accepted)
    rows[3] = office(db, org, "M03", pedi=Status.declined)
    rows[4] = office(db, org, "M04")
    p4 = person(db, org, "Dr. Four Sixteen")
    rng(db, p4, 192, None)
    link(db, rows[4], p4)
    rows[5] = office(db, org, "M05", pedi=Status.accepted)
    link(db, rows[5], p4)
    rows[6] = office(db, org, "M06", pedi=Status.declined)
    p_all = person(db, org, "Dr. Six Allages")
    rng(db, p_all, 0, None)
    link(db, rows[6], p_all)
    rows[7] = office(db, org, "M07")
    rng(db, rows[7], 216, None)
    rows[8] = office(db, org, "M08")
    rng(db, rows[8], 0, 216)
    link(db, rows[8], p4)
    rows[9] = office(db, org, "M09")
    rng(db, rows[9], 0, 36)
    rows[10] = office(db, org, "M10")
    rng(db, rows[10], 192, None)
    rows[11] = office(db, org, "M11")
    rng(db, rows[11], 36, 216, tag_id=cf.id)
    rows[12] = office(db, org, "M12", pedi=Status.accepted)
    rng(db, rows[12], 216, None, tag_id=ao.id, source_url="https://example.org/core")
    rows[13] = office(db, org, "M13", pedi=Status.declined)
    rng(db, rows[13], 216, None, tag_id=ao.id, source_url="https://example.org/core")
    rows[14] = office(db, org, "M14", pedi=Status.declined)
    rng(db, rows[14], 36, 216, tag_id=cf.id)
    rows[15] = office(db, org, "M15", pedi=Status.accepted, touched=("age_ranges",))
    rng(db, rows[15], 216, None, tag_id=ao.id)
    rows[16] = office(db, org, "M16", pedi=Status.accepted, touched=TOUCHED_BOTH)
    rows[17] = office(db, org, "M17")
    rng(db, rows[17], 0, None)
    p_adult = person(db, org, "Dr. Seventeen Adult")
    rng(db, p_adult, 216, None)
    link(db, rows[17], p_adult)
    rows[18] = office(db, org, "M18")
    rng(db, rows[18], 216, None)
    rng(db, rows[18], 36, 216, tag_id=cf.id)
    rows[19] = office(db, org, "M19", pedi=Status.accepted, touched=TOUCHED_BOTH)
    rng(db, rows[19], 0, 228, origin="clinic_pedi_mark")
    rows[20] = office(db, org, "M20", pedi=Status.accepted, touched=TOUCHED_BOTH)
    rng(db, rows[20], 0, 228, origin="clinic_pedi_mark")
    link(db, rows[20], p4)
    rows[21] = office(db, org, "M21", pedi=Status.declined, touched=TOUCHED_BOTH)
    rng(db, rows[21], 216, None, origin="clinic_notes")
    rows[22] = office(db, org, "M22", pedi=Status.accepted)
    rows[23] = office(db, org, "M23", pedi=Status.accepted)
    rng(db, rows[23], 0, 36, tag_id=under3.id)
    rows[24] = office(db, org, "M24", pedi=Status.declined)
    rng(db, rows[24], 156, 228, tag_id=iop.id)
    rows[25] = office(db, org, "M25")
    for m, u in ((0, 72), (72, 156), (156, 216)):
        rng(db, rows[25], m, u)
    rows[26] = office(db, org, "M26")
    rng(db, rows[26], 0, 36)
    rng(db, rows[26], 36, 72)
    rows[27] = office(db, org, "M27", pedi=Status.declined, touched=("age_ranges",))
    rows[28] = office(db, org, "M28")
    for m, u in ((0, 48), (48, 156), (156, 216)):
        rng(db, rows[28], m, u)
    db.commit()
    return rows


MATRIX = {
    # row: (Child, Adult, Age 7)
    "1u": ("N", "N", "N"), "1n": ("N", "N", "N"),
    2: ("L", "N", "L"), 3: ("X", "L", "X"), 4: ("V", "V", "N"), 5: ("L", "V", "L"),
    6: ("X", "L", "X"), 7: ("H", "M", "H"), 8: ("M", "C", "M"), 9: ("P", "H", "H"),
    10: ("P", "M", "H"), 11: ("M", "N", "M"), 12: ("L", "M", "L"), 13: ("X", "M", "X"),
    14: ("M", "L", "M"), 15: ("L", "M", "L"), 16: ("N", "N", "N"), 17: ("M", "M", "M"),
    18: ("M", "M", "M"), 19: ("M", "P", "M"), 20: ("M", "P", "M"), 21: ("H", "M", "H"),
    22: ("L", "N", "L"), 23: ("L", "N", "L"), 24: ("P", "L", "X"), 25: ("M", "H", "M"),
    26: ("P", "H", "H"), 27: ("X", "L", "X"), 28: ("M", "H", "M"),
}


def test_the_tier_matrix_every_cell(client, matrix):
    got = {name: tiers(client, q) for name, q in (("child", CHILD), ("adult", ADULT), ("age7", AGE7))}
    wrong = []
    for row, expected in MATRIX.items():
        oid = matrix[row].id
        actual = tuple(got[q].get(oid, "H") for q in ("child", "adult", "age7"))
        if actual != expected:
            wrong.append((row, expected, actual))
    assert wrong == []


def test_matrix_side_cells(client, matrix):
    # Row 9 with an overlapping clinician on Age 7 is C; row 18 and row 23 at age 2;
    # row 28 at age 3.
    assert code(client, AGE2, matrix[18].id) == "H"
    assert code(client, AGE2, matrix[23].id) == "M"
    assert code(client, AGE3, matrix[28].id) == "M"


def test_row_9_with_an_overlapping_clinician_is_conflict_for_age_7(client, db_session, seeded):
    o = office(db_session, seeded["org"], "Nine Plus")
    rng(db_session, o, 0, 36)
    p = person(db_session, seeded["org"], "Dr. Nine Kids")
    rng(db_session, p, 60, 156)
    link(db_session, o, p)
    db_session.commit()
    assert code(client, AGE7, o.id) == "C"


def test_age_match_follows_the_tier_order(client, matrix):
    order = ["match", "likely", "partial", "via_clinician", "clinician_conflict", "not_recorded",
             "marked_not_pediatric"]
    seen = [o["age_match"] for o in listing(client, CHILD)]
    ranks = [order.index(m) for m in seen]
    assert ranks == sorted(ranks)
    # Without an age query the two fields are null.
    plain = listing(client, {})
    assert all(o["age_match"] is None and o["age_match_text"] is None for o in plain)


def test_show_unknown_off_keeps_tiers_0_to_3(client, matrix):
    shown = {o["age_match"] for o in listing(client, CHILD, show_unknown=False)}
    assert shown <= {"match", "likely", "partial", "via_clinician"}
    ids = {o["id"] for o in listing(client, CHILD, show_unknown=False)}
    assert matrix[3].id not in ids        # X hidden
    assert matrix["1u"].id not in ids     # N hidden
    assert matrix[2].id in ids            # L shown


def test_adult_query_with_show_unknown_off_returns_the_legacy_pedi_no_offices(client, matrix, seeded):
    ids = {o["id"] for o in listing(client, ADULT, show_unknown=False)}
    for row in (3, 6, 14, 27):
        assert matrix[row].id in ids
    assert seeded["offices"]["cardio_pdvc"].id in ids   # the fixture's own Pedi-no office


def test_null_pedi_against_child_and_adult(client, matrix):
    assert code(client, CHILD, matrix["1n"].id) == "N"
    assert code(client, ADULT, matrix["1n"].id) == "N"
    assert code(client, ADULT, matrix["1n"].id, show_unknown=False) == "H"


# ---------------------------------------------------------------------------
# The office-wide marker, through the API
# ---------------------------------------------------------------------------

def test_pedi_yes_plus_a_clinic_approved_program_row_stays_likely(client, db_session, seeded):
    org = seeded["org"]
    ao = tag(db_session, org, "Adult Outpatient")
    o = office(db_session, org, "Marker Yes", pedi=Status.accepted)
    db_session.commit()
    cr = client.post("/change-requests", json={
        "change_type": "update", "office_id": o.id,
        "payload": {"age_ranges": [{"min_age_months": 216, "under_age_months": None, "tag_id": ao.id}]},
    }, headers=STAFF)
    assert cr.status_code == 201, cr.text
    assert client.post(f"/change-requests/{cr.json()['id']}/approve", headers=STEWARD).status_code == 200
    db_session.refresh(o)
    assert "age_ranges" in o.touched_fields
    assert "age_ranges_office_wide" not in o.touched_fields
    assert code(client, CHILD, o.id, show_unknown=False) == "L"


def test_pedi_no_adds_then_removes_a_program_row_and_stays_likely(client, db_session, seeded):
    org = seeded["org"]
    cf = tag(db_session, org, "Child and Family")
    o = office(db_session, org, "Marker No", pedi=Status.declined)
    db_session.commit()
    r = client.patch(f"/offices/{o.id}", json={"age_ranges": [
        {"min_age_months": 36, "under_age_months": 216, "tag_id": cf.id}]}, headers=STEWARD)
    assert r.status_code == 200, r.text
    r = client.patch(f"/offices/{o.id}", json={"age_ranges": []}, headers=STEWARD)
    assert r.status_code == 200, r.text
    db_session.refresh(o)
    assert "age_ranges_office_wide" not in o.touched_fields
    assert code(client, ADULT, o.id) == "L"


def test_clear_all_ages_stamps_the_marker_and_ends_the_hint(client, db_session, seeded):
    o = office(db_session, seeded["org"], "Marker Clear", pedi=Status.declined)
    db_session.commit()
    assert code(client, ADULT, o.id) == "L"
    r = client.patch(f"/offices/{o.id}", json={"age_ranges": [], "age_ranges_cleared": True},
                     headers=STEWARD)
    assert r.status_code == 200, r.text
    db_session.refresh(o)
    assert "age_ranges_office_wide" in o.touched_fields
    assert code(client, ADULT, o.id) == "N"


def test_replacing_the_office_wide_set_ends_the_hint(client, db_session, seeded):
    o = office(db_session, seeded["org"], "Marker Replace", pedi=Status.accepted)
    db_session.commit()
    r = client.patch(f"/offices/{o.id}", json={"age_ranges": [
        {"min_age_months": 216, "under_age_months": None}]}, headers=STEWARD)
    assert r.status_code == 200, r.text
    r = client.patch(f"/offices/{o.id}", json={"age_ranges": []}, headers=STEWARD)
    assert r.status_code == 200, r.text
    db_session.refresh(o)
    assert "age_ranges_office_wide" in o.touched_fields
    # Pedi yes no longer lifts it: no rows, marker stamped -> not recorded.
    assert code(client, CHILD, o.id) == "N"


def test_the_two_key_tests_are_in_the_pinned_as_string_form():
    src = Path(age_filter.__file__).read_text(encoding="utf-8")
    assert 'Office.touched_fields["age_ranges_office_wide"].as_string().is_(None)' in src
    assert 'Office.touched_fields["age_ranges"].as_string().is_(None)' in src
    assert 'Provider.touched_fields["age_ranges"].as_string().isnot(None)' in src
    # The bare form never matches a missing key on SQLite: refused.
    assert not re.search(r'touched_fields\["[a-z_]+"\]\.(is_|isnot)\(', src)


# ---------------------------------------------------------------------------
# Order and labels
# ---------------------------------------------------------------------------

def test_a_marked_office_with_a_clinician_ranks_above_an_unmarked_one(client, db_session, seeded):
    org = seeded["org"]
    p = person(db_session, org, "Dr. Synthetic Lee")
    rng(db_session, p, 192, None)
    marked = office(db_session, org, "Aaa Unmarked", pedi=Status.unknown)
    yes = office(db_session, org, "Zzz Marked", pedi=Status.accepted)
    no = office(db_session, org, "Zzz Marked No", pedi=Status.declined)
    for o in (marked, yes, no):
        link(db_session, o, p)
    db_session.commit()

    rows = listing(client, CHILD)
    ids = [o["id"] for o in rows]
    assert ids.index(yes.id) < ids.index(marked.id)
    got = {o["id"]: o for o in rows}
    assert got[yes.id]["age_match"] == "likely"
    assert got[yes.id]["age_match_text"] == "Sees children · ages not confirmed · also through Dr. Synthetic Lee"
    assert got[marked.id]["age_match"] == "via_clinician"
    assert got[marked.id]["age_match_text"] == "Through Dr. Synthetic Lee · confirm at this office"

    rows = listing(client, ADULT)
    ids = [o["id"] for o in rows]
    got = {o["id"]: o for o in rows}
    assert got[no.id]["age_match"] == "likely"
    assert ids.index(no.id) < ids.index(marked.id)
    assert got[no.id]["age_match_text"] == (
        "Does not see children · ages not confirmed · also through Dr. Synthetic Lee")


def test_several_clinicians_are_counted_in_the_label(client, db_session, seeded):
    org = seeded["org"]
    o = office(db_session, org, "Many Clinicians")
    for name in ("Dr. Ann Able", "Dr. Bea Baker", "Dr. Cy Cole"):
        p = person(db_session, org, name)
        rng(db_session, p, 0, None)
        link(db_session, o, p)
    db_session.commit()
    row = next(r for r in listing(client, CHILD) if r["id"] == o.id)
    assert row["age_match_text"] == "Through Dr. Ann Able and 2 others · confirm at this office"


def test_birth_through_18_is_partial_on_adult_below_pedi_no(client, matrix):
    rows = listing(client, ADULT)
    ids = [o["id"] for o in rows]
    got = {o["id"]: o for o in rows}
    assert got[matrix[19].id]["age_match"] == "partial"
    assert got[matrix[19].id]["age_match_text"] == "Sees part of this age group"
    assert ids.index(matrix[3].id) < ids.index(matrix[19].id)


def test_pedi_no_with_an_adolescent_program(client, matrix):
    oid = matrix[24].id
    assert (code(client, CHILD, oid), code(client, ADULT, oid), code(client, AGE7, oid)) == ("P", "L", "X")
    row = next(r for r in listing(client, AGE7) if r["id"] == oid)
    assert row["age_match_text"] == "Marked not pediatric · ages not confirmed"


def test_pedi_no_and_an_untouched_core_person_all_ages(client, matrix):
    assert code(client, CHILD, matrix[6].id) == "X"
    assert code(client, CHILD, matrix[6].id, show_unknown=False) == "H"


def test_clinician_conflict_is_hidden_with_show_unknown_off_and_names_the_record(client, matrix):
    oid = matrix[8].id
    assert code(client, ADULT, oid, show_unknown=False) == "H"
    row = next(r for r in listing(client, ADULT) if r["id"] == oid)
    assert row["age_match"] == "clinician_conflict"
    assert row["age_match_text"] == "Through Dr. Four Sixteen · the office's own record says Children under 18"


def test_clinician_conflict_names_a_page_when_the_row_is_cited(client, db_session, seeded):
    o = office(db_session, seeded["org"], "Cited Conflict")
    rng(db_session, o, 216, None, source_url="https://example.org/ages")
    p = person(db_session, seeded["org"], "Dr. Kid Doc")
    rng(db_session, p, 0, 216)
    link(db_session, o, p)
    db_session.commit()
    row = next(r for r in listing(client, CHILD) if r["id"] == o.id)
    assert row["age_match_text"] == "Through Dr. Kid Doc · the office's own page says Adults 18 and over"


def test_open_ended_queries_match_open_rows(client, matrix):
    assert code(client, ADULT, matrix[7].id) == "M"
    assert code(client, AGE90, matrix[17].id) == "M"


def test_a_touched_tenant_range_is_not_widened_by_an_untouched_core_person(client, db_session, seeded):
    org = seeded["org"]
    touched = office(db_session, org, "Touched Adults", touched=("age_ranges",))
    rng(db_session, touched, 216, None)
    untouched = office(db_session, org, "Untouched Adults")
    rng(db_session, untouched, 216, None)
    p = person(db_session, org, "Dr. Core Everyone")
    rng(db_session, p, 0, None)
    link(db_session, touched, p)
    link(db_session, untouched, p)
    db_session.commit()
    assert code(client, CHILD, touched.id) == "H"
    assert code(client, CHILD, untouched.id) == "C"
    # The person's own touched key makes them count again.
    p.touched_fields = {"age_ranges": "2026-09-21T00:00:00+00:00"}
    db_session.commit()
    assert code(client, CHILD, touched.id) == "C"


def test_a_person_never_hides_an_office(client, db_session, seeded):
    o = office(db_session, seeded["org"], "Person Adults Only")
    p = person(db_session, seeded["org"], "Dr. Grown Ups")
    rng(db_session, p, 216, None)
    link(db_session, o, p)
    db_session.commit()
    assert code(client, CHILD, o.id) == "N"


def test_an_office_wide_row_and_a_program_row_never_join_to_cover(client, db_session, seeded):
    cf = tag(db_session, seeded["org"], "Older Kids")
    o = office(db_session, seeded["org"], "No Join")
    rng(db_session, o, 0, 72)
    rng(db_session, o, 72, 216, tag_id=cf.id)
    db_session.commit()
    assert code(client, CHILD, o.id) == "P"


def test_cover_by_one_programs_set_joined_end_to_end(client, db_session, seeded):
    cf = tag(db_session, seeded["org"], "Kids Program")
    o = office(db_session, seeded["org"], "Program Chain")
    rng(db_session, o, 0, 72, tag_id=cf.id)
    rng(db_session, o, 72, 216, tag_id=cf.id)
    db_session.commit()
    assert code(client, CHILD, o.id) == "M"


def test_chip_labels(client, matrix):
    row = next(r for r in listing(client, CHILD) if r["id"] == matrix[9].id)
    assert row["age_match"] == "partial"
    assert row["age_match_text"] == "Sees part of this age group"
    row = next(r for r in listing(client, CHILD) if r["id"] == matrix[25].id)
    assert row["age_match"] == "match"


# ---------------------------------------------------------------------------
# Exact ages
# ---------------------------------------------------------------------------

def test_exact_ages_against_month_precise_rows(client, db_session, seeded):
    org = seeded["org"]
    u18 = office(db_session, org, "Under Eighteen")
    rng(db_session, u18, 0, 216)
    b17m = office(db_session, org, "Birth To 17 Months")
    rng(db_session, b17m, 0, 18)
    b23m = office(db_session, org, "Birth To 23 Months")
    rng(db_session, b23m, 0, 24)
    b18 = office(db_session, org, "Birth To 18")
    rng(db_session, b18, 0, 228)
    db_session.commit()
    # 17 years 11 months, typed as 17: [204, 216).
    assert code(client, {"age_from_months": "204", "age_under_months": "216"}, u18.id) == "M"
    # 20 months: [20, 21) does not reach "Birth through 17 months".
    assert code(client, {"age_from_months": "20", "age_under_months": "21"}, b17m.id) == "H"
    assert code(client, {"age_from_months": "23", "age_under_months": "24"}, b23m.id) == "M"
    assert code(client, {"age_from_months": "24", "age_under_months": "25"}, b23m.id) == "H"
    assert code(client, AGE18, b18.id) == "M"


def test_age_18_against_the_legacy_term(client, matrix):
    assert code(client, AGE18, matrix[19].id) == "M"
    # The Pedi-yes mark reads as ages under 18
    # (PEDI_YES_TOP 216), so at exact age 18 a mark-only Pedi-yes office is
    # no longer likely -- it is "not recorded". Pedi no at 18 stays likely.
    assert code(client, AGE18, matrix[2].id) == "N"
    assert code(client, AGE18, matrix[3].id) == "L"
    assert code(client, ADULT, matrix[2].id) == "N"


# ---------------------------------------------------------------------------
# Parameters: refusals, old flags, the clamp
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("params, text", [
    ({"age_from_months": "12x7"}, "Enter the age as a whole number."),
    ({"age_from_months": "7.5"}, "Enter the age as a whole number."),
    ({"age_from_months": "-3"}, "Enter the age as a whole number."),
    ({"age_from_months": "0", "age_under_months": "abc9"}, "Enter the age as a whole number."),
    ({"age_from_months": "1081"}, "Ages from 90 up are searched as 90 or older."),
    ({"age_from_months": "84", "age_under_months": "1081"}, "Ages from 90 up are searched as 90 or older."),
    ({"age_from_months": "99999999"}, "Ages from 90 up are searched as 90 or older."),
    ({"age_from_months": "96", "age_under_months": "96"}, "That age range is not valid."),
    ({"age_from_months": "96", "age_under_months": "84"}, "That age range is not valid."),
    ({"age_under_months": "84"}, "That age range is not valid."),
])
def test_age_parameter_refusals_are_fixed_text(client, seeded, params, text):
    for path in ("/offices", "/offices/groups"):
        r = client.get(path, params=params, headers=STAFF)
        assert r.status_code == 400
        assert r.json()["detail"] == text
        for value in params.values():
            if value not in ("0",):
                assert value not in r.text


def test_both_old_flags_are_refused(client, seeded):
    r = client.get("/offices", params={"pedi_only": "true", "adult_only": "true"}, headers=STAFF)
    assert r.status_code == 400
    assert r.json()["detail"] == "Choose Child or Adult, not both."


def test_old_flags_map_to_the_chips(client, matrix):
    assert tiers(client, {"pedi_only": "true"}) == tiers(client, CHILD)
    assert tiers(client, {"adult_only": "true"}) == tiers(client, ADULT)
    # An age parameter wins over an old flag.
    assert tiers(client, {"pedi_only": "true", **AGE7}) == tiers(client, AGE7)


def test_the_90_and_over_clamp(client, matrix):
    r = client.get("/offices", params={"age_from_months": "1080"}, headers=STAFF)
    assert r.status_code == 200
    assert code(client, AGE90, matrix[7].id) == "M"


def test_sort_pedi_falls_back_to_the_default(client, seeded):
    assert "pedi" not in offices_router.SORTABLE
    assert "pedi" not in offices_router.GROUP_SORTABLE
    a = client.get("/offices", params={"sort": "pedi"}, headers=STAFF).json()
    b = client.get("/offices", params={"sort": "provider_name"}, headers=STAFF).json()
    assert [o["id"] for o in a] == [o["id"] for o in b]
    g = client.get("/offices/groups", params={"sort": "pedi"}, headers=STAFF)
    assert g.status_code == 200


def test_a_total_order_across_pages(client, db_session, seeded):
    for _i in range(7):
        office(db_session, seeded["org"], "Same Name", pedi=Status.accepted)
    db_session.commit()
    full = [o["id"] for o in listing(client, CHILD)]
    paged = []
    for offset in range(0, len(full), 2):
        r = client.get("/offices", params={**CHILD, "limit": "2", "offset": str(offset),
                                           "show_unknown": "true"}, headers=STAFF)
        paged += [o["id"] for o in r.json()]
        assert int(r.headers["X-Total-Count"]) == len(full)
    assert paged == full
    assert len(set(paged)) == len(paged)


# ---------------------------------------------------------------------------
# Groups
# ---------------------------------------------------------------------------

def test_groups_order_by_their_lowest_tier_and_roll_up_ages(client, db_session, seeded):
    org = seeded["org"]
    a1 = office(db_session, org, "Alpha Practice", location="Waukesha")
    rng(db_session, a1, 0, 216)
    a2 = office(db_session, org, "Alpha Practice", location="New Berlin")
    rng(db_session, a2, 216, None)
    office(db_session, org, "Aaa Unknown Practice", location="Waukesha")
    b1 = office(db_session, org, "Beta Practice", location="Waukesha")
    rng(db_session, b1, 0, 216)
    b2 = office(db_session, org, "Beta Practice", location="New Berlin")
    rng(db_session, b2, 0, 216)
    db_session.commit()

    r = client.get("/offices/groups", params={**CHILD, "show_unknown": "true"}, headers=STAFF)
    assert r.status_code == 200, r.text
    names = [g["provider_name"] for g in r.json()]
    assert names.index("Alpha Practice") < names.index("Aaa Unknown Practice")
    groups = {g["provider_name"]: g for g in r.json()}
    # Alpha's Adults-only site is hidden on a child query, so its one matching site agrees.
    assert groups["Beta Practice"]["ages_text"] == "Children under 18"
    assert all(s["age_match"] for s in groups["Beta Practice"]["sites"])

    r = client.get("/offices/groups", headers=STAFF)
    groups = {g["provider_name"]: g for g in r.json()}
    assert groups["Alpha Practice"]["ages_text"] == "Varies by location"
    assert "age_ranges" in groups["Alpha Practice"]["varies"]
    assert "age_ranges" not in groups["Beta Practice"]["varies"]


def test_group_count_matches_its_shown_sites(client, db_session, seeded):
    org = seeded["org"]
    office(db_session, org, "Gamma Practice", location="Waukesha")
    g2 = office(db_session, org, "Gamma Practice", location="New Berlin")
    rng(db_session, g2, 216, None)
    db_session.commit()
    r = client.get("/offices/groups", params={**CHILD, "show_unknown": "true"}, headers=STAFF)
    g = next(x for x in r.json() if x["provider_name"] == "Gamma Practice")
    assert g["site_count"] == len(g["sites"]) == 1


# ---------------------------------------------------------------------------
# Response fields: ages_text, ages_note, nudges
# ---------------------------------------------------------------------------

def _one(client, oid, headers=STAFF):
    r = client.get(f"/offices/{oid}", headers=headers)
    assert r.status_code == 200, r.text
    return r.json()


def test_ages_text_states(client, db_session, seeded, matrix):
    assert _one(client, matrix["1u"].id)["ages_text"] == "Ages not recorded"
    assert _one(client, matrix[2].id)["ages_text"] == "Sees children · ages not confirmed"
    assert _one(client, matrix[3].id)["ages_text"] == "Does not see children · ages not confirmed"
    assert _one(client, matrix[11].id)["ages_text"] == (
        "Ages 3 through 17 (Child and Family); other programs not recorded")
    assert _one(client, matrix[12].id)["ages_text"] == (
        "Adults 18 and over (Adult Outpatient) · Sees children · ages not confirmed")
    assert _one(client, matrix[4].id)["ages_text"] == "Clinicians: Ages 16 and up"
    assert _one(client, matrix[26].id)["ages_text"] == "Children under 3 · Ages 3 through 5"
    # With office-wide rows, program rows stay out of the cell.
    assert _one(client, matrix[18].id)["ages_text"] == "Adults 18 and over"


def test_age_ranges_and_clinician_ranges_fields(client, matrix, seeded, db_session):
    from app.models import Tag
    cf_id = db_session.query(Tag.id).filter(Tag.org_id == seeded["org"].id, Tag.name == "Child and Family").scalar()
    body = _one(client, matrix[18].id)
    assert body["age_ranges"] == [
        {"min_age_months": 36, "under_age_months": 216, "program": "Child and Family",
         "tag_id": cf_id, "tag_type": "service", "origin": "", "text": "Ages 3 through 17"},
        {"min_age_months": 216, "under_age_months": None, "program": None,
         "tag_id": None, "tag_type": None, "origin": "", "text": "Adults 18 and over"},
    ]
    body = _one(client, matrix[4].id)
    assert body["clinician_age_ranges"][0]["full_name"] == "Dr. Four Sixteen"
    assert body["clinician_age_ranges"][0]["ranges"][0]["text"] == "Ages 16 and up"
    # A clinician's own lead carries no tag context of its own (the tag
    # context covers office program rows, not a person's lead).
    assert body["clinician_age_ranges"][0]["ranges"][0]["tag_id"] is None


def test_ages_note_for_seeded_confirmed_and_edited_offices(client, db_session, seeded):
    org = seeded["org"]
    seeded_mark = office(db_session, org, "Seeded Mark", pedi=Status.accepted, touched=TOUCHED_BOTH)
    rng(db_session, seeded_mark, 0, 228, origin="clinic_pedi_mark")
    from_notes = office(db_session, org, "Seeded Notes", touched=TOUCHED_BOTH)
    rng(db_session, from_notes, 60, None, origin="clinic_notes")
    changed = office(db_session, org, "Seeded Changed", pedi=Status.declined, touched=TOUCHED_BOTH)
    rng(db_session, changed, 0, 228, origin="clinic_pedi_mark")
    edited = office(db_session, org, "Edited", touched=TOUCHED_BOTH)
    rng(db_session, edited, 60, None)
    confirmed_no = office(db_session, org, "Confirmed No", pedi=Status.declined)
    db_session.commit()

    body = _one(client, seeded_mark.id)
    assert body["ages_note"] == "From the office's Pedi mark · not confirmed"
    # Confirmations are no longer recorded (nudges are gone): the note reads the origin only.
    notes_body = _one(client, from_notes.id)
    assert notes_body["ages_note"] == "From this office's notes · not confirmed"
    assert notes_body["ages_confirmed_by"] is None
    assert _one(client, changed.id)["ages_note"] == "From the office's Pedi mark, since changed · not confirmed"
    assert _one(client, edited.id)["ages_note"] is None
    no_body = _one(client, confirmed_no.id)
    assert no_body["ages_note"] is None and no_body["ages_confirmed_by"] is None
    # A grid cell keeps the plain hint.
    assert _one(client, confirmed_no.id)["ages_text"] == "Does not see children · ages not confirmed"


def test_a_confirm_of_the_old_mark_never_shows_under_a_new_one(client, db_session, seeded):
    o = office(db_session, seeded["org"], "Mark Moved", pedi=Status.accepted)
    db_session.commit()
    assert _one(client, o.id)["ages_note"] is None


def test_a_seeded_office_gaining_a_program_row_keeps_its_note(client, db_session, seeded):
    org = seeded["org"]
    iop = tag(db_session, org, "Adult IOP")
    o = office(db_session, org, "Seeded Plus Program", pedi=Status.accepted, touched=TOUCHED_BOTH)
    rng(db_session, o, 0, 228, origin="clinic_pedi_mark")
    db_session.commit()
    r = client.patch(f"/offices/{o.id}", json={"age_ranges": [
        {"min_age_months": 0, "under_age_months": 228},
        {"min_age_months": 216, "under_age_months": None, "tag_id": iop.id}]}, headers=STEWARD)
    assert r.status_code == 200, r.text
    assert r.json()["ages_note"] == "From the office's Pedi mark · not confirmed"


def test_the_listing_loads_ages_in_batches(client, db_session, seeded, matrix):
    """No N+1: the number of statements for a page does not grow with the page."""
    from sqlalchemy import event
    engine = db_session.get_bind()
    counts = []

    def count(*_a, **_k):
        counts[-1] += 1

    event.listen(engine, "before_cursor_execute", count)
    try:
        for limit in ("5", "30"):
            counts.append(0)
            r = client.get("/offices", params={**CHILD, "limit": limit, "show_unknown": "true"},
                           headers=STAFF)
            assert r.status_code == 200
    finally:
        event.remove(engine, "before_cursor_execute", count)
    assert counts[1] <= counts[0] + 2


def test_a_labelled_band_list(client, matrix):
    oid = matrix[28].id
    assert code(client, CHILD, oid) == "M"
    assert code(client, AGE3, oid) == "M"


# ---------------------------------------------------------------------------
# Cross-tenant
# ---------------------------------------------------------------------------

@pytest.fixture()
def org_b(db_session):
    b = Organization(name="Synthetic Other Clinic", slug="synthetic-other-clinic")
    db_session.add(b)
    db_session.flush()
    return b


def test_org_b_rows_never_reach_org_a(client, db_session, seeded, org_b):
    a_office = office(db_session, seeded["org"], "Org A Unknown")
    b_person = person(db_session, org_b, "Dr. Org B")
    rng(db_session, b_person, 0, None)
    db_session.commit()
    a_id, b_org, b_pid = a_office.id, org_b.id, b_person.id
    # Forged rows the keys would refuse: org B's range and link on org A's office.
    forge(db_session, "INSERT INTO age_ranges (org_id, office_id, min_age_months, under_age_months, "
                      "source_url, source_class, origin) VALUES (?, ?, 0, NULL, '', '', '')", (b_org, a_id))
    forge(db_session, "INSERT INTO office_providers (org_id, office_id, provider_id, source_url, source_class) "
                      "VALUES (?, ?, ?, '', '')", (b_org, a_id, b_pid))

    assert code(client, CHILD, a_id) == "N"
    body = client.get(f"/offices/{a_id}", headers=STAFF).json()
    assert body["age_ranges"] == []
    assert body["clinician_age_ranges"] == []
    assert age_filter.load_clinician_ranges(db_session, seeded["org"].id, [a_id]) == {}


def test_core_offices_never_read_the_legacy_term(client, db_session):
    core = Organization(name="Synthetic Core", slug="synthetic-core", kind="core")
    db_session.add(core)
    db_session.flush()
    db_session.add(User(org_id=core.id, username="coreuser", email="core@example.org",
                        auth_email="core@example.org", role=Role.staff))
    o = office(db_session, core, "Core Yes", pedi=Status.accepted)
    db_session.commit()
    rows = listing(client, CHILD, headers=auth_headers("core@example.org"))
    assert {r["id"]: r["age_match"] for r in rows}[o.id] == "not_recorded"
