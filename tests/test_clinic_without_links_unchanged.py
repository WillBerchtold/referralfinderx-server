"""What a clinic's users see must not change when specialty links and aliases exist elsewhere.

An organization with no `office_specialties` rows and no `office_aliases`
must get byte-identical search and facet
responses before and after those features. "Before" is
`tests/fixtures/clinic_golden.json`, captured by `tests/clinic_golden.py`
on the earlier code (the module copied in, `python tests/clinic_golden.py
<out>`). "After" is the same capture on this checkout: every status, every
count header and every response body must match to the byte.

The second test adds a master-shaped organization WITH links and aliases --
including rows that break the composite keys on purpose -- next to the
clinic, and requires the clinic's answers to stay byte-identical: another
organization's links never reach a clinic's screens.
"""
from __future__ import annotations

import pytest

import json
from pathlib import Path

from sqlalchemy import text

from app.models import Office, OfficeAlias, OfficeSpecialty, Organization, Specialty

from . import clinic_golden

# The golden capture was made when Family Medicine and Pediatrics were hidden categories. The proof here is that
# other features leave the clinic's reads unchanged, so it runs with that list filled
# (tests/fixtures/reserved-categories.json); the shipped list is empty (tests/test_hidden_categories_default.py).
pytestmark = pytest.mark.usefixtures("filled_reserved_list")

GOLDEN = Path(__file__).resolve().parent / "fixtures" / "clinic_golden.json"

# The golden file is re-captured, never edited by hand, when a read gains or loses a field. Each re-capture
# replaced a body only where removing the changed keys gave back the earlier body exactly. The changes so far:
# GET /offices/{id} carries `address_line`; reserved-category offices are hidden at read time (9 sites become 7 in
# every list and search, their one-specialty searches find 0, the person who works only there lists no office, the
# directory record of the hidden office answers 404 like a missing one); the catalog's own Family Medicine and
# Pediatrics rows are no longer offered as picks; the two GET /specialties reads gain `"specialist_referred": null`
# on every option; every office object gains `"town": null, "place": null` and `"closing_on": null`; every account
# object in the POST /users and GET /users reads gains and later loses `"microsoft_linked"`; the one
# GET /offices/{id} read ("office-one") gains `"name_editable": true`; every office read loses
# `"ages_confirmed_by_badge"`, `"nudges"` and `"verified_by_badge"`.
OWNER_RULED_404 = {"office-directory"}


def _golden() -> dict:
    return json.loads(GOLDEN.read_text(encoding="utf-8"))


def _assert_identical(now: dict, before: dict) -> None:
    assert sorted(now) == sorted(before)
    for key in sorted(before):
        assert now[key]["url"] == before[key]["url"], key
        assert now[key]["status"] == before[key]["status"], (key, now[key]["body"][:300])
        assert now[key]["headers"] == before[key]["headers"], key
        assert now[key]["body"] == before[key]["body"], (
            f"{key} ({before[key]['url']}) changed for the clinic:\n"
            f"before: {before[key]['body'][:600]}\nafter:  {now[key]['body'][:600]}")


def test_a_clinic_person_page_is_byte_identical():
    """The person-page fallback reads only a person's
    own citations, which a clinic has none of -- its person page is
    unchanged byte for byte (also covered inside the full comparison)."""
    before = _golden()["person"]
    assert before["url"].startswith("/directory/people/")
    assert json.loads(before["body"])["specialty"] == ""


def test_the_golden_capture_covers_every_search_and_facet_read():
    before = _golden()
    assert len(before) == 47
    assert all(v["status"] in (200, 201) for k, v in before.items()
               if not k.startswith("accounts-create-") and k not in OWNER_RULED_404)
    assert all(before[k]["status"] == 404 for k in OWNER_RULED_404)
    assert {"edit-direct", "edit-create", "edit-request-approve", "after-db-specialty-ids"} <= set(before)
    assert {"search-cardiology", "specialties", "subspecialties", "offices-cardiology", "groups-cardiology",
            "layers-cardiology", "affected-cardiology", "person"} <= set(before)
    # The clinic Master's account reads and adds, captured the same way.
    assert {"accounts-list", "accounts-create-password", "accounts-create-link", "accounts-create-duplicate",
            "accounts-create-by-advanced", "accounts-list-after"} <= set(before)
    assert before["accounts-create-password"]["status"] == 201


def test_a_clinic_with_no_links_or_aliases_answers_byte_for_byte_as_before(tmp_path):
    db = clinic_golden.make_session(str(tmp_path / "clinic.db"))
    try:
        data = clinic_golden.build_clinic(db)
        assert db.query(OfficeSpecialty).count() == 0 and db.query(OfficeAlias).count() == 0
        _assert_identical(clinic_golden.capture(db, data), _golden())
    finally:
        db.close()


def test_another_organizations_links_and_aliases_never_change_the_clinic(tmp_path):
    db = clinic_golden.make_session(str(tmp_path / "clinic.db"))
    try:
        data = clinic_golden.build_clinic(db)
        clinic = data["org"]
        master = Organization(name="Fixture Master Shaped (org)", slug="fixture-master-shaped")
        db.add(master)
        db.flush()
        rows = {name: Specialty(org_id=master.id, name=name)
                for name in ("Cardiology", "Family Medicine", "Pulmonology", "Podiatry")}
        db.add_all(rows.values())
        db.flush()
        # A negative id (SQLite hands out max(id) + 1), so the office the edit
        # section creates in the clinic gets the id it got in the earlier capture.
        m_office = Office(id=-1, org_id=master.id, provider_name="Valley Heart Master Copy",
                          specialty="Cardiology")
        db.add(m_office)
        db.flush()
        from app import specialty_links
        specialty_links.set_specialties(db, master.id, m_office, ["Cardiology", "Pulmonology", "Podiatry"],
                                        main="Cardiology")
        db.add(OfficeAlias(org_id=master.id, office_id=m_office.id, alias="Valley Heart North", kind="clinic_name"))
        db.commit()
        # Rows the composite keys refuse, written with keys off: a master link
        # and a master alias on the clinic's own offices.
        north = data["offices"]["cardio_north"].id
        family = data["offices"]["family"].id
        with db.get_bind().connect() as conn:
            conn.exec_driver_sql("PRAGMA foreign_keys=OFF")
            conn.execute(text(
                "INSERT INTO office_specialties (org_id, office_id, specialty_id, is_main, position, created_at) "
                "VALUES (:org, :office, :spec, 0, 3, CURRENT_TIMESTAMP)"),
                {"org": master.id, "office": family, "spec": rows["Podiatry"].id})
            conn.execute(text(
                "INSERT INTO office_aliases (org_id, office_id, alias, kind, noted_at, source) "
                "VALUES (:org, :office, 'Valley Stray Name', 'clinic_name', CURRENT_TIMESTAMP, '')"),
                {"org": master.id, "office": north})
            conn.commit()
            conn.exec_driver_sql("PRAGMA foreign_keys=ON")
        assert db.query(OfficeSpecialty).filter(OfficeSpecialty.org_id == clinic.id).count() == 0
        _assert_identical(clinic_golden.capture(db, data), _golden())
    finally:
        db.close()


def test_a_demo_and_a_second_clinic_beside_the_clinic_change_nothing(tmp_path):
    """A demo clinic with links,
    aliases, master lineage and its own Master account, and a second clinic,
    sit in the same database as the clinic. Every read and edit the
    clinic's people make answers byte for byte as in the earlier capture."""
    from app import specialty_links


    from ._specialty_links import turn_on_specialty_links
    from app.models import Role, User

    db = clinic_golden.make_session(str(tmp_path / "clinic.db"))
    try:
        data = clinic_golden.build_clinic(db)
        demo = Organization(name="Second Sample Clinic", slug="second-sample-clinic")
        turn_on_specialty_links(demo)
        scan = Organization(name="Third Sample Clinic", slug="third-sample-clinic")
        turn_on_specialty_links(scan)
        db.add_all([demo, scan])
        db.flush()
        for n, org in enumerate((demo, scan)):
            specs = {name: Specialty(org_id=org.id, name=name) for name in ("Cardiology", "Pulmonology")}
            db.add_all(specs.values())
            db.flush()
            # Negative ids, as above: the clinic's own new office keeps its earlier id.
            office = Office(id=-10 - n, org_id=org.id, provider_name="Valley Heart North",
                            specialty="Cardiology", core_source_id=500 + n)
            db.add(office)
            db.flush()
            specialty_links.set_specialties(db, org.id, office, ["Cardiology", "Pulmonology"], main="Cardiology")
            db.add(OfficeAlias(org_id=org.id, office_id=office.id, alias="Valley Heart", kind="clinic_name"))
        db.add(User(org_id=demo.id, username="demo_master", email="master@second-sample.example.org",
                    auth_email="master@second-sample.example.org", role=Role.owner, analytics_excluded=True))
        db.commit()
        assert db.query(OfficeSpecialty).filter(OfficeSpecialty.org_id == data["org"].id).count() == 0
        _assert_identical(clinic_golden.capture(db, data), _golden())
    finally:
        db.close()
