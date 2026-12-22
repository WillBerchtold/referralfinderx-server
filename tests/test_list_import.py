"""A clinic's own list, read into the app's format and added to its own directory (app/list_import.py,
app/list_import_add.py).

The list's rules (the column allow-list, the notes refusal, the row and cell caps, the screens, the fingerprint),
the rules match against the organization's own directory, and the offices the list adds.

Fictional data only: `.example`, 555 numbers, invented names.
"""
from __future__ import annotations

import json
import re
from datetime import datetime, timezone

import pytest

from app import list_import, list_import_add, models
from app.list_import import (
    CELL_CAPS,
    CELL_COLUMNS,
    COLUMNS,
    NOTES_SENTENCE,
    ListLead,
    ListRefused,
    PatientInformationRefused,
    leads_from_rows,
    parse_list,
    screen_for_patient_information,
)
from app.list_import_add import ListAdded, add_list_offices, match
from app.models import ChangeRequest, InsurancePlan, Office, OfficeInsuranceStatus, Status, Town

from .conftest import auth_headers

LIST_COLUMNS = ["name", "specialty", "subspecialty", "town", "state", "phone", "fax", "new patients", "children",
                "Spanish"]
NEW_COLUMNS = ["street", "postal code", "website"]
WITH_NEW = LIST_COLUMNS + NEW_COLUMNS
SPECIALTIES = ["Cardiology", "Dermatology", "Neurology", "Urology", "Podiatry"]
HOME_TOWNS = ["Waukesha", "New Berlin", "Caledonia", "Sheboygan", "Twin Lakes", "Jefferson", "Brookfield"]
ENGINE = "ReferralFinderX data hygiene engine"

# The fingerprint of fictional_rows(900) sent with the ten original columns; pinned so the list rules in
# app/list_import.py never change it.
FINGERPRINT_900_OLD_COLUMNS = "bfe754ddf44c8bf6abd6fcfb4a94fb1e784ba9cff90ae4b7967e7e1a3c6a9490"

SYNTHETIC = {
    "ssn": "SYNTHETIC SSN 000-00-0000",
    "dob": "SYNTHETIC DOB 01/01/1900",
    "mrn": "SYNTHETIC MRN TEST0000",
    "member-id": "SYNTHETIC member ID TEST0000",
    "patient-name": "SYNTHETIC patient Zzsynthetic",
}
FLAGGED_TAIL = ("TEST0000", "Zzsynthetic", "000-00-0000", "01/01/1900")


def fictional_rows(n: int, *, repeat_tail: int = 20) -> list[list[str]]:
    """`n` rows in LIST_COLUMNS order; the last `repeat_tail` rows repeat the name and town of the first ones, so
    there are n - repeat_tail distinct locations."""
    rows = []
    for i in range(n):
        j = i if i < n - repeat_tail else i - (n - repeat_tail)
        rows.append([f"Example Clinic {j:04d}", SPECIALTIES[j % 5], "", HOME_TOWNS[j % 7], "WI",
                     f"262-555-{j % 10000:04d}", "", "", "", ""])
    return rows


def _with_new_cells(rows):
    """Each fictional row extended with a street, a ZIP and a website, as a list with the three columns."""
    out = []
    for i, row in enumerate(rows):
        out.append(list(row) + [f"{100 + i % 800} Gatewood Road", f"029{i % 10}{(i // 10) % 10}",
                                f"https://clinic-{i:04d}.example"])
    return out


def _refusal(columns, rows) -> ListRefused:
    with pytest.raises(ListRefused) as excinfo:
        parse_list(columns, rows)
    return excinfo.value


def _said(refusal: ListRefused) -> str:
    """Everything a refusal carries back to a caller."""
    return json.dumps(refusal.detail())


# ---------------------------------------------------------------------------
# The list's rules (app/list_import.py).
# ---------------------------------------------------------------------------


def test_a_900_row_list_gives_its_count_and_a_stable_fingerprint():
    """900 rows (880 distinct name+town) are counted, screened and fingerprinted."""
    parsed = parse_list(LIST_COLUMNS, fictional_rows(900))
    assert len(parsed.rows) == 900 and parsed.locations == 880 and parsed.columns == LIST_COLUMNS
    assert isinstance(parsed.fingerprint, str) and len(parsed.fingerprint) >= 32


def test_the_same_list_has_the_same_fingerprint_and_one_changed_cell_changes_it():
    """The fingerprint is a function of the accepted rows alone."""
    rows = fictional_rows(900)
    changed = [list(r) for r in rows]
    changed[450][5] = "262-555-0161"
    one = parse_list(LIST_COLUMNS, rows).fingerprint
    two = parse_list(LIST_COLUMNS, [list(r) for r in rows]).fingerprint
    three = parse_list(LIST_COLUMNS, changed).fingerprint
    assert one == two and one != three


def test_insurer_columns_are_taken_with_their_y_n_u_cells():
    """`insurer:<name>` columns are on the allow-list."""
    columns = ["name", "town", "state", "insurer:Example Health Plan", "insurer:Coastline Care"]
    rows = [["Example Clinic 0001", "Caledonia", "WI", "Y", "N"], ["Example Clinic 0002", "New Berlin", "WI", "U", "Y"]]
    parsed = parse_list(columns, rows)
    assert len(parsed.rows) == 2 and parsed.columns == columns


@pytest.mark.parametrize("bad", ["notes", "Notes ", "comments", "NOTES", "patient notes", "address"])
def test_a_column_outside_the_allow_list_is_refused(bad):
    """Notes in any spelling (and any other column off the list) is refused column_not_accepted."""
    refusal = _refusal(["name", "town", bad], [["Example Clinic 0001", "Caledonia", "x"]])
    assert refusal.code == "column_not_accepted"
    if bad in ("notes", "Notes ", "comments"):
        assert NOTES_SENTENCE in _said(refusal)
    assert "Example Clinic 0001" not in _said(refusal)


def test_a_patient_information_hit_is_refused_naming_the_row_number_only():
    """A row that reads as patient information (the screen's own patterns) refuses the whole list, names row 37
    and nothing it said."""
    rows = fictional_rows(60)
    rows[36][0] = "Social security on file"
    refusal = _refusal(LIST_COLUMNS, rows)
    assert re.search(r"\brow\s*37\b", _said(refusal), re.I), _said(refusal)
    assert "Social security" not in _said(refusal) and "Example Clinic 00" not in _said(refusal)


def test_a_cell_the_phi_guard_refuses_is_refused_and_never_echoed():
    """phi_guard.check_value runs on the row first; the value is not echoed."""
    refusal = _refusal(["name", "town"], [["Heart Clinic 123-45-6789", "Caledonia"]])
    assert "123-45-6789" not in _said(refusal)


def test_a_list_just_under_the_body_cap_is_taken():
    """A valid list of about 0.95 MB (under the process-wide 1 MB body cap) is taken whole."""
    columns = ["name", "specialty", "town", "state", "phone", "fax"]
    pad = "Harbour Light Wellness Example Studio Annex"

    def row(i):
        return [f"Example Clinic {i:04d} {pad} {pad} {pad} {pad}"[:195], "Cardiology", HOME_TOWNS[i % 7], "WI",
                f"262-555-{i:04d}", ""]

    per_row = len(json.dumps(row(1))) + 2
    fits = [row(i) for i in range(int(950_000 / per_row))]
    assert 900_000 < len(json.dumps(fits)) < 1_000_000 and len(fits) <= 5000
    assert len(parse_list(columns, fits).rows) == len(fits)


def test_5001_rows_are_refused_and_5000_are_taken():
    """At most 5,000 rows."""
    short = [[f"Example Clinic {i:04d}", "Caledonia"] for i in range(5001)]
    assert _refusal(["name", "town"], short).code == "list_too_long"
    assert len(parse_list(["name", "town"], short[:5000]).rows) == 5000


def test_a_cell_is_at_most_200_characters_or_its_columns_own_length():
    """The per-cell cap is 200 characters; a column of the office's own text is as long as the office keeps it, so a
    clinic's own download always loads again."""
    long_town = "Harbour " + "x" * 193
    assert len(long_town) == 201
    assert _refusal(["name", "town"], [["Example Clinic 0001", long_town]]).code == "cell_too_long"
    parse_list(["name", "town"], [["Example Clinic 0001", long_town[:200]]])
    assert CELL_CAPS == {"name": 400, "subspecialty": 400, "street": 300, "website": 500, "tags": 400,
                         "doctor": 10_000}
    for column, cap in CELL_CAPS.items():
        columns = ["name", "town"] if column == "name" else ["name", "town", column]
        at = columns.index(column)
        row = ["Example Clinic 0001", "Caledonia", ""][:len(columns)]
        row[at] = "x" * cap
        parse_list(columns, [row])
        row[at] = "x" * (cap + 1)
        assert _refusal(columns, [row]).code == "cell_too_long", column


def test_the_allow_list_and_the_cells_hold_street_postal_code_and_website():
    """COLUMNS holds street / postal code / website, CELL_COLUMNS the three cells, ListLead the three
    attributes."""
    assert COLUMNS["street"] == "street"
    assert COLUMNS["postal code"] == "postal_code"
    assert COLUMNS["website"] == "website"
    assert {"street", "postal_code", "website"} <= set(CELL_COLUMNS)
    assert set(COLUMNS.values()) == set(CELL_COLUMNS)
    lead = ListLead(row_no=1, provider_name="Example Clinic", location="Caledonia", phone="",
                    street="7032 Howell Road", postal_code="53108", website="https://x.example")
    assert (lead.street, lead.postal_code, lead.website) == ("7032 Howell Road", "53108", "https://x.example")


def test_a_900_row_list_with_street_zip_and_website_is_kept_cell_for_cell():
    """900 rows with Street / ZIP / Website columns are kept; the accepted cells hold what was sent."""
    rows = _with_new_cells(fictional_rows(900))
    parsed = parse_list(WITH_NEW, rows)
    assert len(parsed.rows) == 900 and parsed.columns == WITH_NEW
    first = parsed.rows[0]
    assert (first["street"], first["postal_code"], first["website"]) == (rows[0][10], rows[0][11], rows[0][12])


def test_a_list_without_the_new_columns_has_its_pinned_fingerprint():
    """The 900-row list with the ten old columns answers the pinned fingerprint."""
    assert parse_list(LIST_COLUMNS, fictional_rows(900)).fingerprint == FINGERPRINT_900_OLD_COLUMNS


def test_a_list_with_the_new_columns_takes_them_and_fingerprints_differently():
    """The same 900 rows sent with the three new columns are accepted and fingerprint differently from the list
    without them (the fingerprint is canonical over the columns sent)."""
    rows = fictional_rows(900)
    plain = parse_list(LIST_COLUMNS, rows).fingerprint
    assert plain == FINGERPRINT_900_OLD_COLUMNS
    taken = parse_list(WITH_NEW, _with_new_cells(rows))
    assert taken.columns == WITH_NEW and taken.fingerprint != plain


def test_street_is_taken_and_a_notes_column_beside_it_is_still_refused():
    """The list with street is taken; the same list with a notes column is refused and the note never echoed."""
    columns = ["name", "town", "street"]
    rows = [["Example Clinic 0001", "Caledonia", "7032 Howell Road"]]
    refusal = _refusal(columns + ["notes"], [r + ["Left a voicemail"] for r in rows])
    assert "Left a voicemail" not in _said(refusal)
    assert parse_list(columns, rows).columns == columns


def test_a_new_column_cell_that_reads_as_patient_information_refuses_the_list():
    """Patient-shaped text in the street cell refuses the whole list, never echoed."""
    parse_list(["name", "town", "street"], [["Example Clinic 0001", "Caledonia", "7032 Howell Road"]])   # taken
    refusal = _refusal(["name", "town", "street"], [["Example Clinic 0001", "Caledonia", "SSN 123-45-6789 on file"]])
    assert "123-45-6789" not in _said(refusal)


@pytest.mark.parametrize("kind", sorted(SYNTHETIC))
def test_a_patient_shaped_cell_is_refused_and_never_echoed(kind):
    refusal = _refusal(["name", "town"], [["Harbour Heart Example", "Caledonia"], [SYNTHETIC[kind], "Caledonia"]])
    for fragment in FLAGGED_TAIL:
        assert fragment not in _said(refusal)


@pytest.mark.parametrize("kind", sorted(SYNTHETIC))
def test_a_patient_shaped_insurer_column_name_is_refused_and_never_echoed(kind):
    from app import phi_guard

    with pytest.raises((ListRefused, phi_guard.PhiRefused)) as excinfo:
        parse_list(["name", "town", f"insurer:{SYNTHETIC[kind]}"], [["Harbour Heart Example", "Caledonia", "Y"]])
    said = _said(excinfo.value) if isinstance(excinfo.value, ListRefused) else str(excinfo.value)
    for fragment in FLAGGED_TAIL:
        assert fragment not in said


def test_a_refused_header_names_the_column_number_only():
    """A header the screen refuses (its "social security" words) that the door check lets by: the column number,
    never the header."""
    refusal = _refusal(["name", "town", "insurer:Social Security Example"], [["Harbour Heart Example", "Caledonia", "Y"]])
    assert refusal.code == "patient_information" and refusal.detail()["column"] == 3
    assert "Social Security Example" not in _said(refusal)


@pytest.mark.parametrize("header", ["insurer:Notes", "insurer:Patient comments", "insurer:notes", "insurer:Memo"])
def test_an_insurer_column_named_like_notes_is_refused_with_the_notes_sentence(header):
    refusal = _refusal(["name", "town", header], [["Harbour Heart Example", "Caledonia", "Y"]])
    assert refusal.code == "column_not_accepted"
    assert NOTES_SENTENCE in _said(refusal)
    assert header not in _said(refusal)


def test_an_insurer_name_holding_memo_is_not_a_notes_column():
    assert not list_import.is_notes_column("insurer:Memorial Example Health Plan")
    assert list_import.is_notes_column("Memorial notes")
    assert list_import.check_columns(["name", "insurer:Memorial Example Health Plan"])[1] == (
        "insurer", "Memorial Example Health Plan")


# The patient-information screen on its own.

def _row(**over):
    base = dict(id=1, provider_name="Example Family Health", specialty="Family Medicine",
                subspecialty="", town="Caledonia", location="", address_line="7032 Howell Road",
                phone="262-555-0100", fax="262-555-0101", website="https://family-health.example",
                site_label="Main", is_closed=False)
    base.update(over)
    return base


def test_the_screen_passes_ordinary_rows():
    screen_for_patient_information([_row(), _row(id=2, provider_name="Not taking new patients (call ahead)")])


@pytest.mark.parametrize("field,value", [
    ("provider_name", "Patient DOB: 1/2/1990"),
    ("specialty", "SSN 123-45-6789 on file"),
    ("address_line", "See patient name: John Smith"),
])
def test_the_screen_refuses_a_file_with_patient_information(field, value):
    with pytest.raises(PatientInformationRefused):
        screen_for_patient_information([_row(**{field: value})])


def test_the_screen_does_not_flag_the_bare_word_patient():
    """Mentioning patients in general terms ("not taking new patients") is expected and is not patient
    information."""
    screen_for_patient_information([_row(provider_name="Example Health (not accepting new patients)")])


def test_leads_from_rows_fills_the_three_new_attributes():
    """`leads_from_rows` fills street, postal_code and website (and the state code) from the accepted cells."""
    leads = leads_from_rows(parse_list(WITH_NEW, LC_ROWS[:2]).rows)
    assert [(x.street, x.postal_code, x.website) for x in leads] == [
        ("11145 Five and 1/2 Mile Road, Suite 104", "53108", "https://harbour-derm.example"),
        ("2480 Stahl Road", "53081-1234", "paddock-lake-heart.example")]
    assert [x.state for x in leads] == ["WI", "WI"]


# ---------------------------------------------------------------------------
# The match and the add (app/list_import_add.py).
# ---------------------------------------------------------------------------

LC_ROWS = [
    # name, specialty, subspecialty, town, state, phone, fax, new patients, children, Spanish, street, ZIP, website
    ["Harbour Dermatology Example", "Dermatology", "", "Caledonia", "WI", "262-555-0118", "", "", "", "",
     "11145 Five and 1/2 Mile Road, Suite 104", "53108", "https://harbour-derm.example"],
    ["Paddock Lake Heart Example", "Cardiology", "", "Sheboygan", "WI", "262-555-0120", "", "", "", "",
     "2480 Stahl Road", "53081-1234", "paddock-lake-heart.example"],
    ["Eugene Eye Example", "Ophthalmology", "", "Eugene", "OR", "458-555-0100", "", "", "", "",
     "534 Floral Avenue", "97401", "https://eugene-eye.example/visit"],
]

ROWS = [
    # name, specialty, subspecialty, town, state, phone, fax, new patients, children, Spanish, insurer
    ["Waukesha Heart", "Cardiology", "", "Waukesha", "WI", "262-555-0100", "", "", "", "", "Y"],
    ["Waukesha General", "Cardiology", "", "Waukesha", "WI", "262-555-0161", "", "", "", "", "N"],
    ["Harbour Dermatology Example", "Dermatology", "Mohs Surgery", "Caledonia", "WI", "262-555-0118",
     "262-555-0119", "Yes", "Yes", "No", "Y"],
    ["Paddock Lake Heart Example", "Cardiovascular Medicine", "", "Sheboygan", "WI", "262-555-0120", "", "No", "No",
     "Yes", "U"],
    ["Holistic Wellness Example", "Holistic Wellness", "", "Twin Lakes", "WI", "262-555-0121", "", "", "", "", "N"],
    ["Eugene Eye Example", "Ophthalmology", "", "Eugene", "OR", "458-555-0100", "", "Yes", "", "", "Y"],
    ["Madison Heart Example", "Cardiology", "", "Madison", "MN", "971-555-0101", "", "", "", "", ""],
]
ROWS_COLUMNS = LIST_COLUMNS + ["insurer:Example Health Plan"]
STATES = ["WI", "OR"]
LIST_TOWNS = [("Waukesha", "WI", "Waukesha"), ("New Berlin", "WI", "Waukesha"), ("Caledonia", "WI", "Racine"),
              ("Sheboygan", "WI", "Sheboygan"), ("Twin Lakes", "WI", "Kenosha"), ("Jefferson", "WI", "Jefferson"),
              ("Brookfield", "WI", "Waukesha"), ("Eugene", "OR", "Lane")]
AT = datetime(2026, 10, 18, tzinfo=timezone.utc)


def _with_towns(db, org):
    have = {(n, st) for n, st in db.query(Town.name, Town.state).filter(Town.org_id == org.id)}
    db.add_all([Town(org_id=org.id, name=n, state=st, county=c) for n, st, c in LIST_TOWNS if (n, st) not in have])
    db.commit()
    return org


def _directory_office(db, org, name, town, phone):
    office = Office(org_id=org.id, provider_name=name, specialty="Cardiology", location=town, phone=phone,
                    new_patients=Status.unknown, pedi=Status.unknown, spanish=Status.unknown, notes="",
                    is_closed=False)
    db.add(office)
    db.commit()
    return office


def _clinic(db, seeded):
    """The seeded clinic, with the list's towns and the two offices the list's first rows name."""
    org = _with_towns(db, seeded["org"])
    _directory_office(db, org, "Waukesha Heart", "Waukesha", "262-555-0100")
    _directory_office(db, org, "Waukesha General", "Waukesha", "262-555-0110")
    return org


def _match_and_add(db, org, columns=ROWS_COLUMNS, rows=ROWS):
    """The list read, matched against the clinic's own directory, its excluded rows added (one transaction)."""
    before = {n for (n,) in db.query(Office.provider_name).filter_by(org_id=org.id)}
    report = match(db, org, leads_from_rows(parse_list(columns, rows).rows))
    added = add_list_offices(db, org, report.excluded_leads, STATES, at=AT)
    db.commit()
    return report, added, before


def test_the_match_counts_their_list_and_writes_no_directory_value(db_session, seeded):
    """Same name and town with an agreeing phone: current; another phone: updated and a conflict; another name
    with one office's phone: identified (and a second row landing on that office, a conflict); not found:
    excluded. The match writes nothing."""
    org = _clinic(db_session, seeded)
    leads = [
        ListLead(row_no=1, provider_name="Waukesha Heart", location="Waukesha, WI", phone="(262) 555-0100"),
        ListLead(row_no=2, provider_name="Waukesha General", location="Waukesha", phone="262-555-0161"),
        ListLead(row_no=3, provider_name="PH Cardiology Group", location="New Berlin", phone="2625550100"),
        ListLead(row_no=4, provider_name="Nowhere Clinic", location="Neenah", phone=""),
    ]

    def directory():
        return sorted((o.org_id, o.provider_name, o.phone, o.location, o.new_patients.value, o.notes or "")
                      for o in db_session.query(Office).all())

    before = directory()
    report = match(db_session, org, leads)
    assert report.counts() == {"leads": 4, "current": 1, "updated": 1, "identified": 1, "excluded": 1,
                               "conflicts": 2}
    assert [lead.provider_name for lead in report.excluded_leads] == ["Nowhere Clinic"]
    db_session.expire_all()
    assert directory() == before


def test_the_in_state_rows_not_in_their_directory_are_the_offices_added(db_session, seeded):
    """The excluded in-state rows (computed here from the fixture) are the offices added; the outside-states row
    is counted and not added."""
    org = _clinic(db_session, seeded)
    report, added, before = _match_and_add(db_session, org)
    expected = [r for r in ROWS if r[4] in STATES and r[0] not in before]
    assert len(expected) == 4
    assert sorted(o.provider_name for o in added.added) == sorted(r[0] for r in expected)
    counts = report.counts()
    assert (counts["leads"], counts["current"], counts["updated"], counts["excluded"]) == (7, 1, 1, 5)
    assert added.sentence() == "4 added from their list, not checked yet; 1 outside their states left out"
    assert added.count == 4 and added.outside == 1


def test_an_added_office_has_their_fields_new_patients_blank_and_no_notes_or_checks(db_session, seeded):
    """Name, specialty (normalized), subspecialty, town, phone, fax; Yes kept for children and Spanish, anything
    else blank; new patients blank; notes empty; verified_at null; no insurance from the Y/N columns."""
    org = _clinic(db_session, seeded)
    _report, added, _before = _match_and_add(db_session, org)
    by_name = {o.provider_name: o for o in added.added}
    derm = by_name["Harbour Dermatology Example"]
    assert (derm.specialty, derm.subspecialty, derm.location) == ("Dermatology", "Mohs Surgery", "Caledonia")
    assert (derm.phone, derm.fax) == ("262-555-0118", "262-555-0119")
    assert derm.pedi == Status.accepted and derm.spanish == Status.unknown
    heart = by_name["Paddock Lake Heart Example"]
    assert heart.specialty == "Cardiology"
    assert heart.pedi == Status.unknown and heart.spanish == Status.accepted
    assert by_name["Holistic Wellness Example"].specialty == "Holistic Wellness"
    assert by_name["Eugene Eye Example"].specialty == "Ophthalmology"
    for office in by_name.values():
        assert office.new_patients == Status.unknown
        assert (office.notes or "") == "" and office.verified_at is None and office.verified_by_id is None
        assert office.core_source_id is None and office.is_closed is False
        assert db_session.query(OfficeInsuranceStatus).filter_by(office_id=office.id).count() == 0
    assert db_session.query(InsurancePlan).filter_by(org_id=org.id, name="Example Health Plan").count() == 0


def test_a_lead_outside_the_states_is_not_added_and_is_counted(db_session, seeded):
    """The Minnesota row is in no office of the clinic, and the count says so."""
    org = _clinic(db_session, seeded)
    _report, added, _before = _match_and_add(db_session, org)
    names = {n for (n,) in db_session.query(Office.provider_name).filter_by(org_id=org.id)}
    assert "Madison Heart Example" not in names
    assert added.outside == 1


def test_the_history_row_reads_as_the_clinics_list_not_as_a_person_or_the_engine(client, db_session, seeded):
    """One `clinic_list` row per added office, no submitter, not queued; the clinic's history route returns it as
    that type and names neither a person nor the data hygiene engine."""
    org = _clinic(db_session, seeded)
    _report, added, _before = _match_and_add(db_session, org)
    rows = db_session.query(ChangeRequest).filter_by(org_id=org.id, change_type="clinic_list").all()
    assert sorted(r.office_id for r in rows) == sorted(o.id for o in added.added)
    for row in rows:
        assert row.submitted_by is None and row.processed_by is None and row.status != "Pending"
    headers = auth_headers("steward@example.org")
    office = added.added[0]
    shown = client.get(f"/offices/{office.id}/history", headers=headers)
    assert shown.status_code == 200, shown.text[:300]
    events = [e for e in shown.json()["events"] if e["change_type"] == "clinic_list"]
    assert len(events) == 1
    assert events[0]["submitted_by"] != ENGINE and events[0]["decided_by"] != ENGINE
    assert "steward" not in (events[0]["submitted_by"] or "").lower()
    filtered = client.get("/history", headers=headers, params={"change_type": "clinic_list"})
    assert filtered.status_code == 200, filtered.text[:300]
    assert len(filtered.json()["events"]) == added.count


def test_a_search_in_the_clinic_finds_their_added_offices(client, db_session, seeded):
    """The added offices are ordinary rows of the clinic's directory."""
    org = _clinic(db_session, seeded)
    _match_and_add(db_session, org)
    found = client.get("/offices", headers=auth_headers("staff@example.org"),
                       params={"name": "Harbour Dermatology Example", "search_field": "provider_name"})
    assert found.status_code == 200, found.text[:300]
    assert [o["provider_name"] for o in found.json()] == ["Harbour Dermatology Example"]


def test_the_added_offices_have_their_specialty_counts(db_session, seeded):
    """The added offices counted by their (normalized, or as typed) specialty."""
    org = _clinic(db_session, seeded)
    _match_and_add(db_session, org)
    assert list_import_add.list_offices_by_specialty(db_session, org.id) == {
        "Dermatology": 1, "Cardiology": 1, "Holistic Wellness": 1, "Ophthalmology": 1}
    assert list_import_add.list_offices(db_session, org.id).count() == 4


def test_the_sentence_names_nameless_and_repeated_rows_only_when_there_are_any():
    assert ListAdded(outside=1).sentence() == (
        "0 added from their list, not checked yet; 1 outside their states left out")
    report = ListAdded(outside=2, nameless=1, repeated=3)
    assert report.sentence() == (
        "0 added from their list, not checked yet; 2 outside their states left out; 1 row with no name left out; "
        "3 repeated rows (same name and town) counted once")
    assert report.leads == 6


def test_the_add_counts_every_excluded_lead(db_session, seeded):
    """Two rows of one new practice make one office (one repeated), a row with no name makes none (one nameless),
    and the sentence's parts add up to the excluded leads."""
    rows = [
        # name, specialty, subspecialty, town, state, phone, fax, new patients, children, Spanish
        ["Bayview Podiatry Example", "Podiatry", "", "Jefferson", "WI", "262-555-0125", "", "", "", ""],
        ["Bayview Podiatry Example", "Podiatry", "", "Jefferson", "WI", "262-555-0126", "", "", "", ""],
        ["", "Urology", "", "New Berlin", "WI", "262-555-0127", "", "", "", ""],
        ["Madison Heart Example", "Cardiology", "", "Madison", "MN", "971-555-0101", "", "", "", ""],
    ]
    org = _clinic(db_session, seeded)
    report, added, _before = _match_and_add(db_session, org, LIST_COLUMNS, rows)
    db_session.expire_all()
    count = db_session.query(ChangeRequest).filter_by(org_id=org.id, change_type="clinic_list").count()
    assert count == 1
    sentence = added.sentence()
    assert "1 added from their list, not checked yet; 1 outside their states left out" in sentence
    assert "1 repeated row (same name and town) counted once" in sentence
    assert "1 row with no name left out" in sentence
    assert count + added.outside + 1 + 1 == report.counts()["excluded"] == 4


def test_clinic_list_rows_stay_out_of_the_queue(client, db_session, seeded):
    """`clinic_list` is history only. The steward queue (`status=all`) lists none (UNREVIEWED_CHANGE_TYPES names
    it beside `clinic_seed`)."""
    assert "clinic_list" in models.UNREVIEWED_CHANGE_TYPES
    rows = [["Bayview Podiatry Example", "Podiatry", "", "Jefferson", "WI", "262-555-0125", "", "", "", ""]]
    org = _clinic(db_session, seeded)
    _match_and_add(db_session, org, LIST_COLUMNS, rows)
    assert db_session.query(ChangeRequest).filter_by(org_id=org.id, change_type="clinic_list").count() == 1
    queue = client.get("/change-requests", headers=auth_headers("steward@example.org"), params={"status": "all"})
    assert queue.status_code == 200, queue.text[:300]
    assert [r for r in queue.json() if r.get("change_type") == "clinic_list"] == []


def test_added_offices_hold_street_zip_and_website(db_session, seeded):
    """Each added office holds its row's street (address_line), ZIP and website; a bare host gets the https scheme."""
    org = _clinic(db_session, seeded)
    _report, added, _before = _match_and_add(db_session, org, WITH_NEW, LC_ROWS)
    by_name = {o.provider_name: o for o in added.added}
    derm = by_name["Harbour Dermatology Example"]
    assert (derm.address_line, derm.postal_code, derm.website) == (
        "11145 Five and 1/2 Mile Road, Suite 104", "53108", "https://harbour-derm.example")
    heart = by_name["Paddock Lake Heart Example"]
    assert (heart.address_line, heart.postal_code) == ("2480 Stahl Road", "53081-1234")
    assert heart.website == "https://paddock-lake-heart.example"
    assert by_name["Eugene Eye Example"].website == "https://eugene-eye.example/visit"


def test_each_clinic_list_payload_carries_address_line_postal_code_website_and_state(db_session, seeded):
    """The payload of each `clinic_list` request carries address_line, postal_code, website and state (the row's
    own state cell; the town's ", ST" tail when it has none)."""
    rows = [list(r) for r in LC_ROWS]
    rows[1][4] = ""                                    # a row with no state cell of its own
    rows[1][3] = "Sheboygan, WI"                         # its state is the town's ", ST" tail
    org = _clinic(db_session, seeded)
    _match_and_add(db_session, org, WITH_NEW, rows)
    db_session.expire_all()
    requests = (db_session.query(ChangeRequest)
                .filter_by(org_id=org.id, change_type="clinic_list").order_by(ChangeRequest.id).all())
    assert len(requests) == 3
    for cr in requests:
        assert {"address_line", "postal_code", "website", "state"} <= set(cr.payload), cr.payload
    by_name = {cr.payload["provider_name"]: cr.payload for cr in requests}
    derm = by_name["Harbour Dermatology Example"]
    assert (derm["address_line"], derm["postal_code"], derm["website"], derm["state"]) == (
        "11145 Five and 1/2 Mile Road, Suite 104", "53108", "https://harbour-derm.example", "WI")
    assert by_name["Paddock Lake Heart Example"]["state"] == "WI"   # _own_state: the ", ST" tail
    assert by_name["Eugene Eye Example"]["state"] == "OR"


# What the office keeps of a ZIP and a website.

def _org_with_towns(db_session):
    org = models.Organization(name="Columns Fictional Clinic", slug="lc-columns-clinic")
    db_session.add(org)
    db_session.flush()
    db_session.add_all([Town(org_id=org.id, name="Caledonia", state="WI", county="Racine"),
                        Town(org_id=org.id, name="Sheboygan", state="WI", county="Sheboygan")])
    db_session.commit()
    return org


def _lead(n, **cells):
    base = dict(row_no=n, provider_name=f"Columns Example {n}", location="Caledonia", phone=f"262-555-{n:04d}",
                state="WI", specialty="Cardiology")
    base.update(cells)
    return ListLead(**base)


def _add(db_session, org, leads):
    added = add_list_offices(db_session, org, leads, ["WI"], at=datetime.now(timezone.utc))
    db_session.commit()
    return added


@pytest.mark.parametrize("bad", ["javascript:alert(1)", "ftp://x.example", "http://user:pw@x.example.com"])
def test_a_website_that_is_not_a_plain_http_url_is_left_blank_and_counted(db_session, bad):
    org = _org_with_towns(db_session)
    added = _add(db_session, org, [_lead(1, website=bad, street="7032 Howell Road")])
    (office,) = added.added
    assert (office.website or "") == ""
    assert added.website_left_out == 1
    assert office.address_line == "7032 Howell Road"


def test_a_website_over_the_cap_or_with_no_host_is_left_blank_and_a_good_one_kept(db_session):
    from app.schemas import MAX_WEBSITE

    org = _org_with_towns(db_session)
    long_url = "https://" + "a" * MAX_WEBSITE + ".example"
    added = _add(db_session, org, [
        _lead(1, website=long_url), _lead(2, website="https://"), _lead(3, website="http://ok.example/a"),
        _lead(4, website="https://ok4.example"),
    ])
    by_name = {o.provider_name: o for o in added.added}
    assert (by_name["Columns Example 1"].website or "") == "" and (by_name["Columns Example 2"].website or "") == ""
    assert by_name["Columns Example 3"].website == "http://ok.example/a"
    assert by_name["Columns Example 4"].website == "https://ok4.example"
    assert added.website_left_out == 2


def test_a_bare_host_gets_https(db_session):
    org = _org_with_towns(db_session)
    added = _add(db_session, org, [_lead(1, website="clinic.example")])
    assert added.added[0].website == "https://clinic.example"
    assert added.website_left_out == 0


def test_a_zip_that_is_not_five_digits_or_zip_plus_four_is_blank_and_counted(db_session):
    org = _org_with_towns(db_session)
    added = _add(db_session, org, [_lead(1, postal_code="0290"), _lead(2, postal_code="53186-1234"),
                                   _lead(3, postal_code="53186"), _lead(4, postal_code="ABCDE")])
    by_name = {o.provider_name: o for o in added.added}
    assert (by_name["Columns Example 1"].postal_code or "") == ""
    assert by_name["Columns Example 2"].postal_code == "53186-1234"
    assert by_name["Columns Example 3"].postal_code == "53186"
    assert (by_name["Columns Example 4"].postal_code or "") == ""
    assert added.zip_left_out == 2


def test_the_street_cell_is_stored_trimmed_as_address_line(db_session):
    org = _org_with_towns(db_session)
    added = _add(db_session, org, [_lead(1, street="  2480 Stahl Road  ")])
    assert added.added[0].address_line == "2480 Stahl Road"


# The clinic's timeline of a list office (history._changes).

GOLDEN_OFFICE = (
    '[{"field": "provider_name", "kind": "field", "after": "Quay Example Heart Clinic", "current": "Quay Example '
    'Heart Clinic", "still_applies": true}, {"field": "specialty", "kind": "field", "after": "Cardiology", '
    '"current": "Cardiology", "still_applies": true}, {"field": "subspecialty", "kind": "field", "after": "", '
    '"current": "", "still_applies": true}, {"field": "location", "kind": "field", "after": "Caledonia", "current": '
    '"Caledonia", "still_applies": true}, {"field": "phone", "kind": "field", "after": "262-555-0130", "current": '
    '"262-555-0130", "still_applies": true}, {"field": "fax", "kind": "field", "after": "", "current": "", '
    '"still_applies": true}, {"field": "pedi", "kind": "field", "after": "accepted", "current": "accepted", '
    '"still_applies": true}, {"field": "spanish", "kind": "field", "after": "unknown", "current": "unknown", '
    '"still_applies": true}]')
GOLDEN_NONE = (
    '[{"field": "provider_name", "kind": "field", "after": "Quay Example Heart Clinic", "current": null, '
    '"still_applies": null}, {"field": "specialty", "kind": "field", "after": "Cardiology", "current": null, '
    '"still_applies": null}, {"field": "subspecialty", "kind": "field", "after": "", "current": null, '
    '"still_applies": null}, {"field": "location", "kind": "field", "after": "Caledonia", "current": null, '
    '"still_applies": null}, {"field": "phone", "kind": "field", "after": "262-555-0130", "current": null, '
    '"still_applies": null}, {"field": "fax", "kind": "field", "after": "", "current": null, '
    '"still_applies": null}, {"field": "pedi", "kind": "field", "after": "accepted", "current": null, '
    '"still_applies": null}, {"field": "spanish", "kind": "field", "after": "unknown", "current": null, '
    '"still_applies": null}]')


def _added_one(db, org, **cells):
    lead = ListLead(row_no=1, provider_name="Quay Example Heart Clinic", location="Caledonia", phone="262-555-0130",
                    state="WI", specialty="Cardiology", children="yes", **cells)
    (office,) = add_list_offices(db, org, [lead], ["WI"], at=AT).added
    db.commit()
    return office, db.query(ChangeRequest).filter(ChangeRequest.office_id == office.id).one()


def test_a_list_office_without_street_or_website_reads_as_before(db_session):
    from app.routers.history import _changes

    org = _org_with_towns(db_session)
    office, cr = _added_one(db_session, org)
    assert "address_line" not in cr.payload and "website" not in cr.payload
    assert json.dumps(_changes(cr, office)) == GOLDEN_OFFICE
    assert json.dumps(_changes(cr, None)) == GOLDEN_NONE


def test_a_typed_street_and_website_still_ride_in_the_payload(db_session):
    org = _org_with_towns(db_session)
    _office, cr = _added_one(db_session, org, street="2077 Sycamore St", website="quay.example")
    assert cr.payload["address_line"] == "2077 Sycamore St"
    assert cr.payload["website"] == "https://quay.example"


def test_the_typed_specialty_key_is_the_one_the_timeline_hides():
    from app.routers import history

    assert list_import_add.TYPED_SPECIALTY_KEY == history.TYPED_SPECIALTY_KEY
    assert list_import_add.CLINIC_LIST == history.CLINIC_LIST


# ---------------------------------------------------------------------------
# Where an added office lands: no default state, the town decides (the clinic is given its towns directly:
# Waukesha and Twin Lakes in WI, Eugene in OR).
# ---------------------------------------------------------------------------

NO_STATE_COLUMNS = ["name", "specialty", "town", "phone"]


def _placed_org(db_session, towns=(("Waukesha", "WI", "Waukesha"), ("Twin Lakes", "WI", "Kenosha"),
                                   ("Eugene", "OR", "Lane"))):
    org = models.Organization(name="Harbour Light Health", slug="harbour-light-health")
    db_session.add(org)
    db_session.flush()
    db_session.add_all([Town(org_id=org.id, name=n, state=st, county=c) for n, st, c in towns])
    db_session.commit()
    return org


def _placed(db_session, org, columns, rows, states=("WI", "OR")):
    report = match(db_session, org, leads_from_rows(parse_list(columns, rows).rows))
    added = add_list_offices(db_session, org, report.excluded_leads, list(states), at=AT)
    db_session.commit()
    db_session.expire_all()
    offices = {o.provider_name: o for o in db_session.query(Office).filter_by(org_id=org.id)
               if o.provider_name.endswith(" Example")}
    return added, offices


def test_a_list_without_a_state_column_places_rows_by_tail_or_town_and_counts_the_rest(db_session):
    """A ", OR" tail gives OR (added, town Eugene), ", MN" is outside; a town of one of their states gives that
    state; an unknown, blank or other-state town is left out and counted in the new clause."""
    org = _placed_org(db_session)
    rows = [
        ["Tail Eugene Example", "Cardiology", "Eugene, OR", "458-555-0101"],      # tail OR, a town of OR: added
        ["Tail Madison Example", "Cardiology", "Madison, MN", "971-555-0100"],  # tail MN: outside their states
        ["Plain Waukesha Example", "Dermatology", "Waukesha", "262-555-0131"],  # one of their towns: added (WI)
        ["Unknown Town Example", "Dermatology", "Atlantis", "262-555-0132"],       # not a town: left out
        ["Blank Town Example", "Dermatology", "", "262-555-0133"],                 # no town: left out
        ["Plain Madison Example", "Dermatology", "Madison", "262-555-0134"],     # not their town, no state: left out
    ]
    result, added = _placed(db_session, org, NO_STATE_COLUMNS, rows)
    assert sorted(added) == ["Plain Waukesha Example", "Tail Eugene Example"]
    towns = {t.id: (t.name, t.state) for t in db_session.query(Town).filter_by(org_id=org.id)}
    eugene = added["Tail Eugene Example"]
    assert eugene.location == "Eugene" and towns[eugene.town_id] == ("Eugene", "OR")
    assert towns[added["Plain Waukesha Example"].town_id] == ("Waukesha", "WI")
    assert ("2 added from their list, not checked yet; 1 outside their states left out; "
            "3 with a town not in their states left out") in result.sentence()
    assert result.town_not_found == 3 and result.outside == 1


def test_a_one_state_clinic_never_gives_an_unknown_town_its_state(db_session):
    """With WI the only state, a row with no state and a town that is not an WI town is not added as an
    WI office."""
    org = _placed_org(db_session, towns=(("Waukesha", "WI", "Waukesha"),))
    rows = [["Lone Waukesha Example", "Cardiology", "Waukesha", "262-555-0135"],
            ["Lone Springfield Example", "Cardiology", "Springfield", "262-555-0136"],
            ["Lone Blank Example", "Cardiology", "", "262-555-0137"]]
    result, added = _placed(db_session, org, NO_STATE_COLUMNS, rows, states=("WI",))
    assert sorted(added) == ["Lone Waukesha Example"]
    assert ("1 added from their list, not checked yet; 0 outside their states left out; 2 with a town not in "
            "their states left out") in result.sentence()


def test_a_list_with_a_state_column_reads_as_before(db_session):
    """Rows with a state cell keep their rule (no new clause when nothing is left out)."""
    org = _placed_org(db_session)
    rows = [["State Twin Lakes Example", "Cardiology", "", "Twin Lakes", "WI", "262-555-0138", "", "", "", ""]]
    result, added = _placed(db_session, org, LIST_COLUMNS, rows)
    assert sorted(added) == ["State Twin Lakes Example"]
    assert "with a town not in their states" not in result.sentence() and result.town_not_found == 0


def test_a_state_cell_with_a_town_not_of_that_state_is_left_out_and_counted(db_session):
    """A row WITH a state cell whose town is not a town of that state is left out and counted,
    never added with no town."""
    org = _placed_org(db_session)
    rows = [
        ["Cell Twin Lakes Example", "Cardiology", "", "Twin Lakes", "WI", "262-555-0145", "", "", "", ""],      # added
        ["Cell Tail Example", "Cardiology", "", "Waukesha, WI", "WI", "262-555-0146", "", "", "", ""],   # added
        ["Cell Wakefieldtown Example", "Cardiology", "", "Wakefieldtown", "WI", "262-555-0147", "", "", "", ""],
        ["Cell Eugene In WI Example", "Cardiology", "", "Eugene", "WI", "262-555-0148", "", "", "", ""],
        ["Cell Blank Town Example", "Cardiology", "", "", "WI", "262-555-0149", "", "", "", ""],
        ["Cell Madison Example", "Cardiology", "", "Madison", "MN", "971-555-0102", "", "", "", ""],      # outside
    ]
    result, added = _placed(db_session, org, LIST_COLUMNS, rows)
    assert sorted(added) == ["Cell Tail Example", "Cell Twin Lakes Example"]
    towns = {t.id: (t.name, t.state) for t in db_session.query(Town).filter_by(org_id=org.id)}
    assert all(o.town_id is not None for o in added.values())
    assert towns[added["Cell Twin Lakes Example"].town_id] == ("Twin Lakes", "WI")
    assert ("2 added from their list, not checked yet; 1 outside their states left out; "
            "3 with a town not in their states left out") in result.sentence()
    assert result.town_not_found == 3 and result.outside == 1


def test_added_offices_get_the_vocabulary_name_and_an_unknown_one_stays_typed_and_listed(db_session):
    """Rows typed cardio and BH become Cardiology and Behavioral Health offices; an unknown name is kept
    as typed and listed; the known short forms are not listed."""
    org = _placed_org(db_session)
    rows = [["Short Cardio Example", "cardio", "", "Waukesha", "WI", "262-555-0139", "", "", "", ""],
            ["Short BH Example", "BH", "", "Waukesha", "WI", "262-555-0140", "", "", "", ""],
            ["Odd Wellness Example", "Holistic Wellness", "", "Waukesha", "WI", "262-555-0141", "", "", "", ""]]
    result, added = _placed(db_session, org, LIST_COLUMNS, rows)
    assert added["Short Cardio Example"].specialty == "Cardiology"
    assert added["Short BH Example"].specialty == "Behavioral Health"
    assert added["Odd Wellness Example"].specialty == "Holistic Wellness"
    assert result.unknown_specialties == ["Holistic Wellness"]


def test_added_offices_take_the_short_form_names_and_pulm_sleep_is_not_unknown(db_session):
    """Hospice/Palliative, Physiotherapy and HemaOnc land on the directory's names (HemaOnc
    exactly where a row typed with the directory's own name lands); Pulm/Sleep is filed under Pulmonology."""
    org = _placed_org(db_session)
    rows = [["Short Hospice Example", "Hospice/Palliative", "", "Waukesha", "WI", "262-555-0152", "", "", "", ""],
            ["Short Physio Example", "Physiotherapy", "", "Waukesha", "WI", "262-555-0153", "", "", "", ""],
            ["Short Pulm Example", "Pulm/Sleep", "", "Waukesha", "WI", "262-555-0154", "", "", "", ""],
            ["Short Hemaonc Example", "HemaOnc", "", "Waukesha", "WI", "262-555-0155", "", "", "", ""],
            ["Long Hemaonc Example", "Hematology and Oncology", "", "Waukesha", "WI", "262-555-0156", "", "", "",
             ""]]
    result, added = _placed(db_session, org, LIST_COLUMNS, rows)
    assert added["Short Hospice Example"].specialty == "Hospice and Palliative Care"
    assert added["Short Physio Example"].specialty == "Physical Therapy"
    assert added["Short Hemaonc Example"].specialty == added["Long Hemaonc Example"].specialty
    assert added["Short Pulm Example"].specialty == "Pulmonology"
    assert "Pulm/Sleep" not in result.unknown_specialties
