"""A spreadsheet's `wait time` and `ages seen` columns (app/list_load.py, app/ages.py read_cell).

A wait time is kept in the clinic's own words, as the office editor keeps it. Ages seen are stored when the cell says
them plainly; any other cell is left blank and named in `blanked`, and the office still loads. How each cell was read is
listed (`ages_read`), and so is every row whose wait or ages cannot be kept. An office already in the directory is never
changed, so a blank cell never clears anything.

Invented offices only: `.example` names and 555 numbers.
"""
from __future__ import annotations

import pytest

from app import ages, list_import, list_load
from app.models import AgeRange, ChangeRequest, Office, Status

from .conftest import auth_headers

OWNER = auth_headers("owner@example.org")
COLUMNS = ["name", "specialty", "phone", "wait time", "ages seen", "children"]


def _row(n, wait="", seen="", children=""):
    return [f"Quay {n} Example", "Cardiology", f"401-555-01{n:02d}", wait, seen, children]


def _notes(loaded):
    """The review's notes on a wait or ages cell: [(row, office, column, typed, reason)]."""
    return [(b["row"], b["name"], b["field"], b["typed"], b["reason"]) for b in loaded["blanked"]]


def _both(client, rows, **extra):
    """The review and then the load, which say the same."""
    review, loaded = _load(client, rows, path="preview", **extra), _load(client, rows, **extra)
    assert (review["blanked"], review["ages_read"]) == (loaded["blanked"], loaded["ages_read"])
    return loaded


def _load(client, rows, columns=COLUMNS, path="apply", **extra):
    res = client.post(f"/list-import/{path}", json={"columns": columns, "rows": rows, **extra}, headers=OWNER)
    assert res.status_code == 200, res.text
    return res.json()


def _kept(db):
    """{office name: (wait time, its age ranges)} of every office a load added."""
    db.expire_all()
    seen: dict = {}
    for row in db.query(AgeRange):
        assert (row.tag_id, row.provider_id, row.origin, row.source_url) == (None, None, "", "")
        seen.setdefault(row.office_id, []).append((row.min_age_months, row.under_age_months))
    return {o.provider_name: (o.booking_delay, sorted(seen.get(o.id, []), key=str))
            for o in db.query(Office) if o.provider_name.startswith("Quay")}


def test_each_office_keeps_its_wait_and_its_ages(client, db_session, seeded):
    rows = [_row(1, "4 to 6 weeks", "Ages 5 through 12"), _row(2, "<2 weeks", "18+"),
            _row(3, "None", "Children under 18; Adults 65 and over"), _row(4, "n/a", "N/A"), _row(5, "", "")]
    review = _load(client, rows, path="preview")
    assert (review["to_add"], review["blanked"]) == (5, [])
    assert _load(client, rows)["added"] == 5
    assert _kept(db_session) == {
        "Quay 1 Example": ("4 to 6 weeks", [(60, 156)]), "Quay 2 Example": ("<2 weeks", [(216, None)]),
        "Quay 3 Example": ("None", [(0, 216), (780, None)]),
        "Quay 4 Example": ("", []), "Quay 5 Example": ("", [])}
    office = db_session.query(Office).filter_by(provider_name="Quay 1 Example").one()
    shown = client.get(f"/offices/{office.id}", headers=OWNER).json()
    assert shown["booking_delay"] == "4 to 6 weeks"
    assert [(a["min_age_months"], a["under_age_months"]) for a in shown["age_ranges"]] == [(60, 156)]


@pytest.mark.parametrize("cell", ["12-May", "2026-05-12", "Call first", "Children", "5", ">18", "0-3; 4-12",
                                  "Children under 18; Ages 5 through 12", "No children", "1-2; 4-5; 7-8; 10-11; 13-14",
                                  "over 12", "over 17", "over 18 months", "Adults (0-17)", "Pediatric (0-17)", "0-12, 65+",
                                  "6 months to 18", "pediatric"])
def test_ages_that_are_not_plain_are_left_blank_and_named(client, db_session, seeded, cell):
    loaded = _both(client, [_row(1, "2 weeks", "All ages"), _row(2, "3 weeks", cell)])
    assert _notes(loaded) == [(2, "Quay 2 Example", "ages seen", cell, list_load.AGES_UNREAD)]
    assert [r["typed"] for r in loaded["ages_read"]] == ["All ages"]
    assert _kept(db_session) == {"Quay 1 Example": ("2 weeks", [(0, None)]), "Quay 2 Example": ("3 weeks", [])}


def test_a_sheet_without_the_columns_loads_as_before(client, db_session, seeded):
    loaded = _load(client, [r[:3] for r in (_row(1), _row(2))], columns=COLUMNS[:3])
    assert (loaded["added"], loaded["blanked"], loaded["ages_read"]) == (2, [], [])
    assert list(_kept(db_session).values()) == [("", []), ("", [])]
    for row in db_session.query(ChangeRequest).filter_by(change_type="clinic_list"):
        assert not {"booking_delay", "age_ranges"} & set(row.payload)


@pytest.mark.parametrize("wait, seen", [("", ""), ("9 months", "Adults 18 and over"), ("", "Call first")])
def test_an_office_already_there_keeps_its_wait_and_ages(client, db_session, seeded, wait, seen):
    _load(client, [_row(1, "4 weeks", "Children under 18")])
    again = _load(client, [_row(1, wait, seen)])
    assert (again["added"], again["already_there"], again["blanked"]) == (0, 1, [])
    assert _kept(db_session) == {"Quay 1 Example": ("4 weeks", [(0, 216)])}


def test_every_reading_is_listed_with_its_offices(client, seeded):
    cells = ["0 to 3", "0 to 3", "0  TO 3", "18+", "Adults", "<18", "over 18", "18 plus", "Adults (18+)", "Call first", ""]
    loaded = _both(client, [_row(n, "", cell) for n, cell in enumerate(cells, start=1)])
    assert [(r["typed"], r["read_as"], r["offices"]) for r in loaded["ages_read"]] == [
        ("0 to 3", "Children under 3", 3), ("18 plus", "Adults 18 and over", 1), ("18+", "Adults 18 and over", 1),
        ("<18", "Children under 18", 1), ("Adults", "Adults 18 and over", 1), ("Adults (18+)", "Adults 18 and over", 1),
        ("over 18", "Adults 18 and over", 1)]


@pytest.mark.parametrize("cell, read", [
    ("<18", [(0, 216)]), ("< 5 years", [(0, 60)]), ("<18 months", [(0, 18)]), ("18 plus", [(216, None)]),
    ("5plus", [(60, None)]), ("6 months plus", [(6, None)]), ("over 18", [(216, None)]), ("Over 65 years", [(780, None)]),
    ("Adults (18+)", [(216, None)]), ("Adults (21 and over)", [(252, None)]), ("<5; 65 plus", [(0, 60), (780, None)])])
def test_short_ways_to_write_ages_are_read(cell, read):
    assert ages.read_cell(cell) == read


def test_over_an_age_never_takes_in_children():
    for age in range(120):
        read = ages.read_cell(f"over {age}")
        assert read == ([(age * 12, None)] if 18 <= age <= 99 else None)


def test_a_repeat_fills_the_wait_and_the_ages_its_office_has_not(client, db_session, seeded):
    loaded = _both(client, [_row(1), _row(1, "4 weeks", ""), _row(1, "", "Children under 18"), _row(1, "4 Weeks", "<18")])
    assert (loaded["added"], loaded["blanked"]) == (1, [])
    assert [(r["typed"], r["offices"]) for r in loaded["ages_read"]] == [("<18", 1), ("Children under 18", 1)]
    assert _kept(db_session) == {"Quay 1 Example": ("4 weeks", [(0, 216)])}


def test_rows_of_one_office_that_differ_are_named(client, db_session, seeded):
    loaded = _both(client, [_row(1), _row(1, "4 weeks", "Children under 18"), _row(1, "9 months", "All ages"),
                            _row(1, "", "<18"), _row(1, "<4 weeks", "18+"), _row(2, "", "18+")])
    office = "Quay 1 Example"
    assert _notes(loaded) == [
        (3, office, "wait time", "9 months", list_load.WAITS_DIFFER.format(row=2, wait="4 weeks")),
        (3, office, "ages seen", "All ages", list_load.AGES_DIFFER.format(row=2, ages="Children under 18")),
        (5, office, "wait time", "<4 weeks", list_load.WAITS_DIFFER.format(row=2, wait="4 weeks")),
        (5, office, "ages seen", "18+", list_load.AGES_DIFFER.format(row=2, ages="Children under 18"))]
    assert [(r["typed"], r["offices"]) for r in loaded["ages_read"]] == [("18+", 1)]
    assert _kept(db_session) == {office: ("4 weeks", []), "Quay 2 Example": ("", [(216, None)])}


def test_the_same_ages_cut_two_ways_do_not_differ(client, db_session, seeded):
    loaded = _both(client, [_row(1, "", "5 to 12; 13 to 17"), _row(1, "", "5 to 17")])
    assert loaded["blanked"] == []
    assert _kept(db_session) == {"Quay 1 Example": ("", [(156, 216), (60, 156)])}


@pytest.mark.parametrize("cells", [("Call first", "5 to 12"), ("5 to 12", "Call first")])
def test_an_ages_cell_that_cannot_be_read_is_named_in_any_row_of_an_office(client, db_session, seeded, cells):
    loaded = _both(client, [_row(1, "", cell) for cell in cells])
    assert _notes(loaded) == [(cells.index("Call first") + 1, "Quay 1 Example", "ages seen", "Call first",
                               list_load.AGES_UNREAD)]
    assert _kept(db_session) == {"Quay 1 Example": ("", [(60, 156)])}


@pytest.mark.parametrize("children, cell, reason", [
    ("No", "5 to 12", list_load.NO_CHILDREN), ("No", "All ages", list_load.NO_CHILDREN),
    ("No", "16+", list_load.NO_CHILDREN), ("No", "0 to 5; 65+", list_load.NO_CHILDREN),
    ("Yes", "18+", list_load.SEES_CHILDREN), ("Yes", "19 to 64", list_load.SEES_CHILDREN)])
def test_ages_that_go_against_the_children_answer_are_left_blank(client, db_session, seeded, children, cell, reason):
    loaded = _both(client, [_row(1, "2 weeks", cell, children)])
    assert _notes(loaded) == [(1, "Quay 1 Example", "ages seen", cell, reason)]
    assert loaded["ages_read"] == []
    assert _kept(db_session) == {"Quay 1 Example": ("2 weeks", [])}
    office = db_session.query(Office).filter_by(provider_name="Quay 1 Example").one()
    assert office.pedi == (Status.accepted if children == "Yes" else Status.declined)


@pytest.mark.parametrize("children, cell", [("No", "18+"), ("No", "Adults"), ("Yes", "All ages"), ("Yes", "16+"),
                                            ("Yes", "0 to 5; 65+"), ("", "5 to 12"), ("", "18+")])
def test_ages_that_go_with_the_children_answer_are_kept(client, db_session, seeded, children, cell):
    assert _both(client, [_row(1, "", cell, children)])["blanked"] == []
    assert _kept(db_session) == {"Quay 1 Example": ("", ages.read_cell(cell))}


@pytest.mark.parametrize("rows, row, cell, reason", [
    ([_row(1, "", "", "No"), _row(1, "", "5 to 12")], 2, "5 to 12", list_load.NO_CHILDREN_ROW.format(row=1)),
    ([_row(1, "", "5 to 12"), _row(1, "", "", "No")], 1, "5 to 12", list_load.NO_CHILDREN_ROW.format(row=2)),
    ([_row(1, "", "5 to 12", "Yes"), _row(1, "", "", "No")], 1, "5 to 12", list_load.NO_CHILDREN_ROW.format(row=2)),
    ([_row(1, "", "", "Yes"), _row(1, "", "18+")], 2, "18+", list_load.SEES_CHILDREN_ROW.format(row=1)),
    ([_row(1, "", "18+", "No"), _row(1, "", "5 to 12", "Yes")], 2, "5 to 12",
     list_load.AGES_DIFFER.format(row=1, ages="18+"))])
def test_a_children_answer_and_ages_in_two_rows_of_one_office(client, db_session, seeded, rows, row, cell, reason):
    loaded = _both(client, rows)
    assert _notes(loaded) == [(row, "Quay 1 Example", "ages seen", cell, reason)]
    assert _kept(db_session) == {"Quay 1 Example": ("", [])}


def test_the_directorys_own_download_keeps_a_children_answer_beside_any_ages_and_names_the_row(client, db_session, seeded):
    rows = [_row(1, "", "Ages 5 through 12", "No"), _row(2, "", "Adults 18 and over", "Yes")]
    loaded = _both(client, rows + [_row(3, "", "Ages 5 through 12", "Yes")], own_list=True)
    assert _notes(loaded) == [
        (1, "Quay 1 Example", "ages seen", "Ages 5 through 12", list_load.NO_CHILDREN_KEPT),
        (2, "Quay 2 Example", "ages seen", "Adults 18 and over", list_load.SEES_CHILDREN_KEPT)]
    assert _kept(db_session) == {"Quay 3 Example": ("", [(60, 156)]), "Quay 1 Example": ("", [(60, 156)]), "Quay 2 Example": ("", [(216, None)])}


@pytest.mark.parametrize("wait", ["3-Feb", "2026-02-03", "2/3/2026", "Feb-03", "3 February 2026", "Feb 3, 2026"])
def test_a_wait_that_is_only_a_date_is_kept_and_named(client, db_session, seeded, wait):
    loaded = _both(client, [_row(1, wait), _row(2, "2-3 weeks"), _row(3, "May"), _row(4, "not until Feb 3"), _row(5, "3 months")])
    assert _notes(loaded) == [(1, "Quay 1 Example", "wait time", wait, list_load.WAIT_IS_A_DATE)]
    assert _kept(db_session)["Quay 1 Example"] == (wait, [])


@pytest.mark.parametrize("wait", ["4", "0", " 12 ", "1.5", "2-3", "2 – 3", "2 to 3", "6+"])
def test_a_wait_that_is_only_a_number_is_kept_and_named(client, db_session, seeded, wait):
    loaded = _both(client, [_row(1, wait), _row(2, "4 weeks"), _row(3, "about 4"), _row(4, "None"), _row(5, "")])
    assert _notes(loaded) == [(1, "Quay 1 Example", "wait time", wait.strip(), list_load.WAIT_HAS_NO_UNIT)]
    assert _kept(db_session)["Quay 1 Example"] == (wait.strip(), [])


def test_the_history_row_names_them(client, db_session, seeded):
    _load(client, [_row(1, "4 weeks", "Children under 18")])
    office = db_session.query(Office).filter_by(provider_name="Quay 1 Example").one()
    payload = db_session.query(ChangeRequest).filter_by(office_id=office.id).one().payload
    assert payload["booking_delay"] == "4 weeks"
    assert payload["age_ranges"] == [{"min_age_months": 0, "under_age_months": 216, "tag_id": None}]
    assert client.get("/history", headers=OWNER, params={"office_id": office.id}).status_code == 200


def test_undo_removes_the_ages_with_the_office_and_keeps_one_whose_ages_changed(client, db_session, seeded):
    loaded = _load(client, [_row(1, "4 weeks", "Children under 18"), _row(2, "", "All ages")])
    office = db_session.query(Office).filter_by(provider_name="Quay 2 Example").one()
    changed = client.patch(f"/offices/{office.id}", headers=OWNER, json={
        "age_ranges": [{"min_age_months": 216, "under_age_months": None}]})
    assert changed.status_code == 200, changed.text
    assert client.post(f"/snapshots/{loaded['snapshot_id']}/restore", headers=OWNER).status_code == 200
    assert _kept(db_session) == {"Quay 2 Example": ("", [(216, None)])}
    assert db_session.query(AgeRange).count() == 1


def test_a_wait_is_as_long_as_the_office_editor_takes_and_never_web_page_code(client, seeded):
    list_import.parse_list(COLUMNS, [_row(1, "x" * 120)])
    for wait, code in (("x" * 121, "cell_too_long"), ("<b>2 weeks", "cell_too_long")):
        with pytest.raises(list_import.ListRefused) as refused:
            list_import.parse_list(COLUMNS, [_row(1, wait)])
        assert (refused.value.code, refused.value.row) == (code, 1)


def test_the_screen_is_told_which_columns_the_server_takes(client, seeded):
    assert client.get("/list-import", headers=OWNER).json()["columns"] == list(list_import.COLUMNS)
    assert {"wait time", "ages seen"} <= set(list_import.COLUMNS)


def test_only_a_wait_of_none_is_an_answer(seeded):
    assert [list_load._wait(w, False) for w in ("None", "none ", "n/a", "-", "unknown", "2 weeks")] == [
        "None", "none ", "", "", "", "2 weeks"]
    assert [list_load._wait(w, True) for w in ("n/a", "-", "unknown")] == ["n/a", "-", "unknown"]


def test_every_range_the_directory_can_hold_reads_back_from_its_own_words():
    bounds = [m for m in range(1440) if m < 24 or m % 12 == 0]
    ranges = [(low, top) for low in bounds for top in [*(b for b in bounds if b > low), None]]
    assert len(ranges) > 10_000
    assert [r for r in ranges if ages.read_cell(ages.format_ranges([r])) != [r]] == []
    # Several at once, with and without a gap between them, up to the most an office holds.
    for low in bounds[:-8]:
        i = bounds.index(low)
        a, b, c, d, e, f, g, h = bounds[i:i + 8]
        for several in ([(a, b), (c, d)], [(a, c), (c, e), (e, g)], [(a, b), (c, d), (e, f), (g, None)],
                        [(a, b), (b, c), (d, f), (g, h)]):
            assert ages.read_cell(ages.format_ranges(several)) == several, several
