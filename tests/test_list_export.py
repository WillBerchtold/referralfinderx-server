"""A Master downloads the clinic's whole list (app/list_export.py, POST /list-export) and the list import reads it back.

The round trip is the point: a directory with accents, commas, quotes, leading zeros, formula-like cells, several
doctors, wait times in any words, ages of every kind, plans with names that read like something else, twin towns, parts
of towns and a town of the clinic's own is downloaded, loaded into another clinic's empty directory, and compared office by office.
`fixtures/list-export/offices.csv` is that download, byte for byte, and `offices-as-read.json` is what the web app
sends for it: the app's own tests hold the same two files, so the pair is proved from both sides.

The rules the file needs are for the file alone (`own_list`): part 5 holds what an ordinary spreadsheet gets instead.

Invented offices only: `.example` names and 555 numbers.
"""
from __future__ import annotations

import csv
import io
import json
import re
import time
from pathlib import Path

import pytest
from sqlalchemy import event

from app import geo_reference, list_export, list_import, list_load
from app.models import (
    AgeRange,
    InsurancePlan,
    Office,
    OfficeInsuranceNodeAnswer,
    OfficeInsuranceStatus,
    OfficeProvider,
    Organization,
    Provider,
    Role,
    Snapshot,
    Status,
    Tag,
    Town,
    UsageEvent,
    User,
)

from .conftest import auth_headers
from .geo_rows import NARRAGANSETT_RI, WAKEFIELD_NARR, load_geo
from .insurer_tree_fixture import DASH, seed_reference

FIXTURES = Path(__file__).parent / "fixtures" / "list-export"
FIRST = auth_headers("master@first.example.org")
EMPTY = auth_headers("master@empty.example.org")
Y, N, U = Status.accepted, Status.declined, Status.unknown

WARWICK = "4400374300"
HAMILTON_MERCER, HAMILTON_ATLANTIC = "3402129310", "3400129280"
# Two towns of one Wisconsin county that share a name: the village and the city of Waukesha.
WAUKESHA_VILLAGE, WAUKESHA_CITY = "5584275", "5584250"
LINKED = f"Ashcombe Health{DASH}Commercial"
# Plans a clinic named itself, that an ordinary list's rules would refuse, turn round or reword.
NAMED = ("Remarkable Health", "Takes Medicaid?", "Non-Medicaid", "Out of Network Plans")
LONG_STREET = "1 Long Example Way, " + "Building " * 25 + "Z"

# name, town key, the office's other fields (`ages`: its ranges, in months), doctors, {plan: answer}
OFFICES = [
    ("Clínica Peña & Núñez Example", "warwick",
     dict(specialty="Cardiology", subspecialty="Electrophysiology, Heart failure", phone="0401 555 0101",
          fax="00401-555-0102", address_line='10 Post Road, Suite 4, "Bay" Building', postal_code="02886",
          website="https://clinica-pena.example", new_patients=Y, pedi=N, spanish=Y,
          booking_delay="4 to 6 weeks; sooner for a \"stat\" referral, call first", ages=[(216, None)]),
     [("José Ñandú", "MD"), ("Ana-María D'Souza", "DO, PHD")], {LINKED: Y, "Harbor Example Plan": N}),
    ('"Eyes, Etc." Example', "warwick",
     dict(specialty="Ophthalmology", phone="401-555-0103", postal_code="02886-1234", new_patients=N,
          booking_delay="<2 weeks", ages=[(0, 6), (24, 36), (60, 156), (780, None)]),
     [("Rita Ames", "LMHCA"), ("Sam Bowen Jr.", ""), ("Lee Cho (Tuesdays)", "M.D."), ("Bea Bowen", "MD / PhD")],
     {"Harbor Example Plan": Y, "Remarkable Health": Y, "Takes Medicaid?": N, "Non-Medicaid": Y}),
    ("=HYPERLINK(1) Example", "wakefield",
     dict(specialty="Dermatology", subspecialty="-Moles", phone="+1 617 555 0104", fax="-617-555-0105",
          address_line="@ the Example Mall", pedi=Y, booking_delay="+/- 3 weeks", ages=[(0, 216)]), [], {}),
    ("'=Quoted Example", "wakefield", dict(specialty="Dermatology", address_line="'+5 Example Street",
                                            ages=[(0, None)]), [], {}),
    ("'Tis Example Clinic", "hamilton mercer", dict(specialty="Podiatry", phone="609-555-0106", postal_code="08690",
                                                    booking_delay="None", ages=[(6, 72)]),
     [], {LINKED: N}),
    ("Shore Feet Example", "hamilton mercer", dict(specialty="Podiatry", phone="609-555-0107", booking_delay="unknown",
                                                   ages=[(60, 156), (156, 216)]), [], {}),
    ("Shore Feet Example", "hamilton atlantic", dict(specialty="Podiatry", phone="609-555-0107"), [], {}),
    ("Shore Feet Example", "hamilton atlantic", dict(specialty="Podiatry", phone="609-555-0108"), [], {}),
    ("Village Bones Example", "waukesha village",
     dict(specialty="Orthopedics", subspecialty="Hand; wrist (adults)", phone="262-555-0109",
          booking_delay="x" * 120, ages=[(1, 2), (6, 24)]), [], {}),
    ("City Bones Example", "waukesha city", dict(specialty="Orthopedics", phone="262-555-0110"), [],
     {"Remarkable Health": N, "Takes Medicaid?": Y, "Non-Medicaid": N, "Out of Network Plans": Y}),
    ("Nowhere Clinic Example", "own", dict(specialty="Example Healing", phone="401-555-0111"), [], {}),
    ("Long Example " + "x" * 300, "warwick", dict(specialty="Cardiology", address_line=LONG_STREET),
     [(f"Doctor{i:03d} Example{i:03d}", "MD") for i in range(40)], {}),
]


def _clinic(db, slug: str, email: str) -> Organization:
    org = Organization(name=f"{slug.title()} Example Clinic", slug=slug)
    db.add(org)
    db.flush()
    db.add(User(org_id=org.id, username=email, email=email, auth_email=email, role=Role.owner))
    db.flush()
    return org


def _fill(db, org) -> None:
    ref = geo_reference.reference()
    towns = {key: Town(org_id=org.id, geoid=geoid, state=ref.towns[geoid]["state"], name=ref.towns[geoid]["name"],
                       county=ref.counties[ref.towns[geoid]["county_id"]]["name"])
             for key, geoid in (("warwick", WARWICK), ("wakefield", NARRAGANSETT_RI),
                                ("hamilton mercer", HAMILTON_MERCER), ("hamilton atlantic", HAMILTON_ATLANTIC),
                                ("waukesha village", WAUKESHA_VILLAGE), ("waukesha city", WAUKESHA_CITY))}
    towns["own"] = Town(org_id=org.id, name="Atlantis Point", state="RI", county="Kent County")
    plans = {LINKED: InsurancePlan(org_id=org.id, name=LINKED, sort_order=1,
                                   insurance_node_id="ashcombe-health.commercial"),
             "Harbor Example Plan": InsurancePlan(org_id=org.id, name="Harbor Example Plan", sort_order=2),
             **{name: InsurancePlan(org_id=org.id, name=name, sort_order=3 + i) for i, name in enumerate(NAMED)}}
    db.add_all([*towns.values(), *plans.values()])
    db.flush()
    shown = {g: d for g, d in db.query(list_load.GeoTown.geoid, list_load.GeoTown.display)}
    for name, where, fields, doctors, answers in OFFICES:
        town = towns[where]
        place = WAKEFIELD_NARR if where == "wakefield" else None
        ages = fields.get("ages", ())
        office = Office(org_id=org.id, provider_name=name, town_id=town.id, place_alias_id=place,
                        location="Wakefield (Narragansett)" if place else shown.get(town.geoid, town.name),
                        **{k: v for k, v in fields.items() if k != "ages"})
        db.add(office)
        db.flush()
        db.add_all(AgeRange(org_id=org.id, office_id=office.id, min_age_months=low, under_age_months=under)
                   for low, under in ages)
        for full_name, credentials in doctors:
            provider = Provider(org_id=org.id, full_name=full_name, credentials=credentials,
                                last_name=full_name.split()[-1])
            db.add(provider)
            db.flush()
            db.add(OfficeProvider(org_id=org.id, office_id=office.id, provider_id=provider.id))
        db.add_all(OfficeInsuranceStatus(office_id=office.id, plan_id=plans[p].id, status=s)
                   for p, s in answers.items())
    db.commit()


@pytest.fixture()
def directory(db_session, seeded):
    """Two clinics: one with the offices above, one with none. `seeded` is a third, whose offices must never show."""
    load_geo(db_session, [WARWICK, NARRAGANSETT_RI, HAMILTON_MERCER, HAMILTON_ATLANTIC, WAUKESHA_VILLAGE,
                          WAUKESHA_CITY])
    seed_reference(db_session)
    first = _clinic(db_session, "first", "master@first.example.org")
    empty = _clinic(db_session, "empty", "master@empty.example.org")
    _fill(db_session, first)
    return {"first": first, "empty": empty}


def _picture(db, org_id: str) -> list:
    """Every office of a clinic with everything the import understands, in a fixed order."""
    db.expire_all()
    towns = {t.id: (t.name, t.state, t.county, t.geoid) for t in db.query(Town).filter_by(org_id=org_id)}
    plans = {p.id: (p.name, p.insurance_node_id) for p in db.query(InsurancePlan).filter_by(org_id=org_id)}
    doctors, answers, ages = {}, {}, {}
    for row in db.query(AgeRange).filter(AgeRange.org_id == org_id, AgeRange.office_id.isnot(None)):
        ages.setdefault(row.office_id, []).append((row.min_age_months, row.under_age_months, row.tag_id))
    for link, person in db.query(OfficeProvider, Provider).join(
            Provider, Provider.id == OfficeProvider.provider_id).filter(OfficeProvider.org_id == org_id):
        doctors.setdefault(link.office_id, []).append((person.full_name, person.credentials))
    for row in db.query(OfficeInsuranceStatus).filter(OfficeInsuranceStatus.plan_id.in_(plans)):
        if row.status != U:
            answers.setdefault(row.office_id, []).append((*plans[row.plan_id], row.status))
    return sorted(((o.provider_name, o.specialty, o.subspecialty, o.location, towns.get(o.town_id), o.place_alias_id,
                    o.address_line, o.postal_code, o.phone, o.fax, o.website, o.new_patients, o.pedi, o.spanish,
                    o.booking_delay, sorted(ages.get(o.id, []), key=str), sorted(doctors.get(o.id, [])), sorted(answers.get(o.id, []), key=str))
                   for o in db.query(Office).filter_by(org_id=org_id)), key=str)


def _as_read(text: str) -> dict:
    """What the web app sends for the file: the cells as written, one apostrophe off a cell the download guarded, each
    run of blanks or line breaks as one space, and the word that this is the directory's own download."""
    columns, *rows = csv.reader(io.StringIO(text.removeprefix("\ufeff"), newline=""))
    guarded = re.compile(r"'(?='*\s*[=+\-@])")
    return {"columns": columns, "own_list": True, "rows": [[" ".join(guarded.sub("", v, count=1).split()) if guarded.match(v)
                                                          else " ".join(v.split()) for v in row] for row in rows]}


def _download(client, headers=FIRST) -> str:
    res = client.post("/list-export", headers=headers)
    assert res.status_code == 200, res.text[:300]
    return res.content.decode("utf-8")


# ── 1. Who ──────────────────────────────────────────────────────────────────────────────────────────────────────

@pytest.mark.parametrize("role", ["lite", "staff", "steward"])
def test_nobody_below_master_can_download_the_list(client, db_session, seeded, role):
    res = client.post("/list-export", headers=auth_headers(f"{role}@example.org"))
    assert res.status_code == 403
    assert "Dunholt" not in res.text
    assert db_session.query(UsageEvent).filter_by(event_type="directory.list_exported").count() == 0


def test_a_signed_out_visitor_cannot_download_the_list(client, seeded):
    res = client.post("/list-export")
    assert res.status_code == 401
    assert "Dunholt" not in res.text


def test_a_master_gets_only_their_own_clinics_offices(client, seeded, directory):
    ours, theirs = _download(client), _download(client, auth_headers("owner@example.org"))
    assert "Shore Feet Example" in ours and "Dunholt" not in ours and "NFP Medicaid" not in ours
    assert "Dunholt Cardiology" in theirs and "Shore Feet" not in theirs and "Harbor Example Plan" not in theirs


# ── 2. The round trip ───────────────────────────────────────────────────────────────────────────────────────────

def test_the_download_loads_into_an_empty_directory_as_the_same_directory(client, db_session, directory):
    before = _picture(db_session, directory["first"].id)
    assert len(before) == len(OFFICES)
    body = _as_read(_download(client))
    review = client.post("/list-import/preview", json=body, headers=EMPTY)
    assert review.status_code == 200, review.text[:400]
    assert (review.json()["to_add"], review.json()["needs_look"]) == (len(OFFICES), 0)
    assert [n["typed"] for n in review.json()["names"] if n["kind"] == "town" and n["outcome"] == "suggest"] == []
    loaded = client.post("/list-import/apply", json=body, headers=EMPTY).json()
    assert loaded["added"] == len(OFFICES)
    assert _picture(db_session, directory["empty"].id) == before
    assert _picture(db_session, directory["first"].id) == before

    # Loaded again, by either clinic, it adds nothing; and the copy downloads as the same file.
    for headers in (EMPTY, FIRST):
        again = client.post("/list-import/apply", json=body, headers=headers).json()
        assert (again["added"], again["already_there"]) == (0, len(OFFICES)), again["look"]
    assert _as_read(_download(client, EMPTY)) == body


def test_what_the_web_app_sends_for_the_file_loads_as_the_same_directory(client, db_session, directory):
    """The app's own tests turn offices.csv into offices-as-read.json; here the server writes the one, byte for byte,
    and loads the other."""
    assert _download(client) == (FIXTURES / "offices.csv").read_bytes().decode("utf-8")
    body = json.loads((FIXTURES / "offices-as-read.json").read_text(encoding="utf-8"))
    loaded = client.post("/list-import/apply", json=body, headers=EMPTY).json()
    assert (loaded["added"], loaded["needs_look"]) == (len(OFFICES), 0)
    assert _picture(db_session, directory["empty"].id) == _picture(db_session, directory["first"].id)


def test_ages_for_one_program_or_one_doctor_are_not_in_the_file(client, db_session, directory):
    """The column speaks for the whole office, so neither may stand in it."""
    org_id = directory["first"].id
    office = db_session.query(Office).filter_by(provider_name="City Bones Example").one()
    doctor = db_session.query(Provider).filter_by(org_id=org_id, full_name="Rita Ames").one()
    tag = Tag(org_id=org_id, name="Example Sports Program", tag_type="service")
    db_session.add(tag)
    db_session.flush()
    db_session.add_all([
        AgeRange(org_id=org_id, office_id=office.id, min_age_months=120, under_age_months=216, tag_id=tag.id),
        AgeRange(org_id=org_id, provider_id=doctor.id, min_age_months=144, under_age_months=None)])
    db_session.commit()
    assert _download(client) == (FIXTURES / "offices.csv").read_bytes().decode("utf-8")


def test_a_line_break_stays_in_the_file_and_is_read_back_as_a_space(client, db_session, directory):
    """The directory's own screens never save a line break, but an older row may hold one."""
    office = db_session.query(Office).filter_by(provider_name="City Bones Example").one()
    office.address_line = "5 Example Street\nSuite 2"
    db_session.commit()
    text = _download(client)
    assert '"5 Example Street\nSuite 2"' in text
    client.post("/list-import/apply", json=_as_read(text), headers=EMPTY)
    copy = db_session.query(Office).filter_by(org_id=directory["empty"].id, provider_name="City Bones Example").one()
    assert copy.address_line == "5 Example Street Suite 2"


def test_every_column_is_one_the_import_takes_and_none_is_missing(client, directory):
    header = _as_read(_download(client))["columns"]
    assert header[:len(list_export.COLUMNS)] == list(list_export.COLUMNS)
    assert set(list_export.COLUMNS) == set(list_import.COLUMNS)
    assert header[len(list_export.COLUMNS):] == [f"insurer:{p}" for p in (LINKED, "Harbor Example Plan", *NAMED)]
    list_import.check_columns(header, own_list=True)


def test_a_directory_with_no_offices_is_a_header_alone(client, directory):
    assert _as_read(_download(client, EMPTY))["rows"] == []


def test_a_closed_office_and_a_hidden_plan_are_left_out(client, db_session, directory):
    db_session.query(Office).filter_by(provider_name="City Bones Example").one().is_closed = True
    db_session.query(InsurancePlan).filter_by(name="Harbor Example Plan").one().hidden = True
    db_session.commit()
    text = _download(client)
    assert "Village Bones Example" in text
    assert "City Bones Example" not in text and "Harbor Example Plan" not in text


def test_an_answer_given_for_a_whole_insurer_shows_under_its_plan(client, db_session, directory):
    org_id = directory["first"].id
    office = db_session.query(Office).filter_by(provider_name="City Bones Example").one()
    db_session.add(OfficeInsuranceNodeAnswer(org_id=org_id, office_id=office.id, node_id="ashcombe-health", status=N))
    db_session.commit()
    body = _as_read(_download(client))
    row = next(r for r in body["rows"] if r[0] == "City Bones Example")
    assert dict(zip(body["columns"], row))[f"insurer:{LINKED}"] == "No"


# ── 3. Cells a spreadsheet program would run ────────────────────────────────────────────────────────────────────

@pytest.mark.parametrize("typed, written", [
    ("=1+1", "'=1+1"), ("+1 401 555 0100", "'+1 401 555 0100"), ("-5", "'-5"), ("@home", "'@home"),
    (" =1+1", "' =1+1"), ("\u00a0=1+1", "'\u00a0=1+1"), ("\uff1d1+1", "'\uff1d1+1"), ("\t=1", "'\t=1"),
    ("'=1+1", "''=1+1"), ("''=1+1", "'''=1+1"),
    ("Bay = Shore", "Bay = Shore"), ("'Tis", "'Tis"), ("", ""), ("02886", "02886"), (None, ""),
])
def test_a_cell_that_starts_like_a_formula_gets_an_apostrophe(typed, written):
    assert list_export.cell(typed) == written


def test_no_cell_of_the_file_starts_like_a_formula(client, directory):
    rows = list(csv.reader(io.StringIO(_download(client).removeprefix("\ufeff"), newline="")))
    assert sum(v.startswith("'") for row in rows for v in row) == 9
    assert [v for row in rows for v in row if v.lstrip().startswith(("=", "+", "-", "@"))] == []


# ── 4. Doctors and towns, written so they read back ─────────────────────────────────────────────────────────────

@pytest.mark.parametrize("name, credentials, written", [
    ("Rita Ames", "", "Rita Ames"),
    ("Rita Ames", "MD, PHD", "Rita Ames, MD, PHD"),
    ("Rita Ames", "LMHCA", "Rita Ames [LMHCA]"),
    ("Sam Bowen, Jr.", "MD", "Sam Bowen, Jr. [MD]"),
    ("Sam Bowen Do", "", "Sam Bowen Do []"),
    ("Dr. Lee Cho", "", "Dr. Lee Cho []"),
    ("Bea Bowen", "MD / PhD", "Bea Bowen [MD / PhD]"),
    ("Bea Bowen", "MD; PhD", "Bea Bowen [MD; PhD]"),
])
def test_a_doctor_is_written_so_the_import_reads_the_same_person(name, credentials, written):
    text = list_export.doctor_text(name, credentials)
    assert text == written
    assert [(d.full_name, d.credentials) for d in list_load.doctors_in(f"{text}; Kim Diaz", own_list=True)] == [
        (name, credentials), ("Kim Diaz", "")]


@pytest.mark.parametrize("name, credentials, written, stored", [
    ("Ames, Rita", "[MD]", "Ames, Rita [(MD)]", ("Ames, Rita", "(MD)")),
    ("Lee Cole [accepting new patients]", "", "Lee Cole (accepting new patients)", ("Lee Cole (accepting new patients)", "")),
])
def test_square_brackets_a_clinic_typed_become_round_once_and_then_stay(name, credentials, written, stored):
    assert list_export.doctor_text(name, credentials) == written
    assert [(d.full_name, d.credentials) for d in list_load.doctors_in(written, own_list=True)] == [stored]
    assert list_export.doctor_text(*stored) == written


def test_a_part_of_a_town_is_read_by_its_shown_name_and_a_bare_name_is_not(directory):
    shown = list_load.town_answer("Wakefield (Narragansett)", "RI", "", "Washington County")
    assert (shown.outcome, shown.standard["geoid"], shown.standard["place_id"]) == (
        "standard", NARRAGANSETT_RI, WAKEFIELD_NARR)
    assert list_load.town_answer("Hamilton", "NJ").outcome == "suggestion"


def test_a_county_that_names_the_town_outranks_a_zip_of_the_next_town(directory):
    """08608 is Trenton's; its post office also serves offices over the line in Hamilton."""
    assert list_load.town_answer("Hamilton", "NJ", "08608").outcome == "suggestion"
    settled = list_load.town_answer("Hamilton", "NJ", "08608", "Mercer County")
    assert (settled.outcome, settled.standard["geoid"]) == ("standard", HAMILTON_MERCER)


# ── 5. The file's own rules are for the file alone ──────────────────────────────────────────────────────────────

SHEET = ["name", "doctor", "specialty", "town", "state", "phone"]


def _sheet_row(**cells) -> list:
    return [{"name": "Quay Heart Example", "specialty": "Cardiology", "town": "Warwick", "state": "RI",
             "phone": "401-555-0120", **cells}.get(c, "") for c in SHEET]


def _load(client, columns, rows, **extra):
    return client.post("/list-import/apply", json={"columns": columns, "rows": rows, **extra}, headers=EMPTY)


def test_in_an_ordinary_sheet_a_doctor_with_brackets_is_the_same_doctor(client, db_session, directory):
    rows = [_sheet_row(doctor="Ames, Rita [MD]"), _sheet_row(name="Pier Bones Example", doctor="Sam Bowen, DO"),
            _sheet_row(name="Dock Bones Example", doctor="Dr. Sam Bowen [DO]"),
            _sheet_row(name="", town="Warwick", doctor="Ames, Rita MD", phone="401-555-0121")]
    loaded = _load(client, SHEET, rows)
    assert loaded.status_code == 200, loaded.text
    assert (loaded.json()["added"], loaded.json()["doctors_added"]) == (4, 2)
    empty = directory["empty"].id
    assert sorted(p.full_name for p in db_session.query(Provider).filter_by(org_id=empty)) == ["Rita Ames", "Sam Bowen"]
    assert db_session.query(Office).filter_by(org_id=empty, provider_name="Rita Ames, MD").count() == 1


NOTE = "Call the front desk first; ask for Example; press two / then hold; leave a number; try again at noon; "


@pytest.mark.parametrize("cells", [{"doctor": (NOTE * 3)[:280]}, {"name": "The office on the corner " * 11},
                                   {"specialty": "x" * 201}])
def test_in_an_ordinary_sheet_a_cell_past_200_characters_is_refused(client, db_session, directory, cells):
    refused = _load(client, SHEET, [_sheet_row(**cells)])
    assert refused.status_code == 422
    assert refused.json()["detail"] == {"code": "cell_too_long", "row": 1,
                                        "message": "Row 1 has a cell longer than 200 characters."}
    assert db_session.query(Provider).filter_by(org_id=directory["empty"].id).count() == 0


def test_in_an_ordinary_sheet_a_heading_is_read_by_its_words(client, directory):
    refused = _load(client, ["name", "town", "state", "insurer:Remarkable Health"], [["Quay Example", "Warwick", "RI", "Y"]])
    assert refused.json()["detail"]["message"] == list_import.NOTES_SENTENCE
    review = client.post("/list-import/preview", headers=EMPTY, json={
        "columns": ["name", "town", "state", "insurer:Non-Medicaid", "insurer:Takes Harbor Example?"],
        "rows": [["Quay Example", "Warwick", "RI", "Y", "Y"]]}).json()
    assert (review["unread_columns"], review["new_plans"]) == (["Non-Medicaid"], ["Harbor Example"])


def test_in_an_ordinary_sheet_a_town_two_places_could_be_is_asked(client, directory):
    columns, row = ["name", "town", "state", "county", "postal code"], ["Quay Example", "Hamilton", "NJ", "Mercer County", "08608"]
    for extra, outcome in (({}, "suggest"), ({"own_list": True}, "standard")):
        names = client.post("/list-import/preview", headers=EMPTY, json={"columns": columns, "rows": [row], **extra}).json()["names"]
        assert [n["outcome"] for n in names if n["kind"] == "town"] == [outcome]


@pytest.mark.parametrize("column", list_import.COLUMNS)
def test_a_cell_of_the_file_is_as_long_as_the_office_keeps_it(column):
    cap = list_import.OWN_CELL_CAPS.get(list_import.COLUMNS[column], list_import.MAX_CELL)
    columns = ["name", column] if column != "name" else ["name"]
    fits = ["Quay Example"] * (len(columns) - 1) + [("ab " * cap)[:cap - 1] + "c"]
    list_import.parse_list(columns, [fits], own_list=True)
    with pytest.raises(list_import.ListRefused) as refused:
        list_import.parse_list(columns, [[*fits[:-1], fits[-1] + "d"]], own_list=True)
    assert refused.value.message == f"Row 1 has a cell longer than {cap} characters."


def test_the_file_is_still_screened(client, directory):
    for columns, row in ((["name", "insurer:MRN: 12345"], ["Quay Example", "Yes"]),
                         (["name", "doctor"], ["Quay Example", "Rita Ames [DOB: 1/2/1980]"])):
        assert _load(client, columns, [row], own_list=True).status_code == 422
    assert _load(client, ["name", "notes"], [["Quay Example", "x"]], own_list=True).status_code == 422


@pytest.mark.parametrize("filler", [" ", "(", "["])
def test_a_cell_of_blanks_or_brackets_is_read_at_once(client, directory, filler):
    rows = [_sheet_row(name=f"Quay {i} Example", doctor="Rita" + filler * 9_800 + "Ames") for i in range(100)]
    start = time.perf_counter()
    review = client.post("/list-import/preview", json={"columns": SHEET, "rows": rows, "own_list": True}, headers=EMPTY)
    assert review.status_code == 200, review.text[:300]
    assert time.perf_counter() - start < 20


# ── 6. The record, and a large list ─────────────────────────────────────────────────────────────────────────────

def test_each_download_is_recorded_with_counts_only(client, db_session, directory):
    _download(client)
    row = db_session.query(UsageEvent).filter_by(event_type="directory.list_exported").one()
    assert row.org_id == directory["first"].id
    details = row.details if isinstance(row.details, dict) else json.loads(row.details)
    assert (details["offices"], details["plans"]) == (len(OFFICES), 2 + len(NAMED))
    assert "Example" not in json.dumps(details)
    assert db_session.query(Snapshot).filter_by(org_id=directory["first"].id).count() == 0


def test_a_large_list_is_read_a_piece_at_a_time_with_nothing_left_open(db_session, directory, monkeypatch):
    """Each piece costs the same few statements however long the list, and its transaction has ended when it is
    sent."""
    monkeypatch.setattr(list_export, "CHUNK_OFFICES", 5)
    export = list_export.Export(db_session, directory["first"].id)
    db_session.commit()
    counts, seen = [], []
    engine = db_session.get_bind()
    event.listen(engine, "before_cursor_execute", lambda *a: seen.append(a[2]))
    pieces = []
    for piece in export.chunks():
        assert not db_session.in_transaction()
        pieces.append(piece)
        counts.append(len(seen))
        seen.clear()
    assert len(pieces) == 1 + 3
    assert counts[0] == 0 and max(counts) <= 5
    assert len(_as_read("".join(pieces))["rows"]) == len(OFFICES)


def test_an_office_removed_while_the_file_is_written_is_skipped(db_session, directory):
    export = list_export.Export(db_session, directory["first"].id)
    db_session.delete(db_session.query(Office).filter_by(provider_name="City Bones Example").one())
    db_session.commit()
    assert len(_as_read("".join(export.chunks()))["rows"]) == len(OFFICES) - 1
