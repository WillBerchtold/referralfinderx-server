"""Typed tags catch-up: the clinic backfill tool.

Run by hand: one held clinic's tag rows + links + switch, from an external
map, with an exact undo. Dry run by default.

Fictional fixture data only. Test maps use the map's row key set
(backfill_clinic_tags.MAP_ROW_KEYS) with fictional values. No real clinic
value is in this suite; checking a real map is a manual step.
"""
from __future__ import annotations

import ast
import json
import os
from pathlib import Path

import backfill_clinic_tags as B
import pytest

from app.models import (
    DirectoryGroup,
    Facility,
    FacilityTag,
    GroupTag,
    Office,
    OfficeSubspecialty,
    OfficeTag,
    Organization,
    Practice,
    PracticeTag,
    Provider,
    ProviderTag,
    Subspecialty,
    Tag,
)

from ._schema_template import create_schema
from ._specialty_links import turn_on_specialty_links

ALLOW = "RFX_BACKFILL_ALLOW_SQLITE"

@pytest.fixture(autouse=True)
def _allow_sqlite(monkeypatch):
    monkeypatch.setenv(ALLOW, "1")


def _row(name, outcome, *, target=None, target_type=None, basis="fictional basis",
         fallback=None, offices=1, note="", recommendation=None,
         unclear_because=None) -> dict:
    """One map row with exactly the real map's key set, fictional values."""
    return {"clinic_name": name, "offices": offices, "outcome": outcome,
            "target": target, "target_type": target_type, "basis": basis,
            "library_fallback_tag": fallback, "note": note,
            "recommendation": recommendation, "unclear_because": unclear_because}


def _map(*rows) -> dict:
    """A map from row dicts, with a matching counts block."""
    counts = {"auto_library_tag": 0, "specialty_not_tag": 0,
              "clinic_mark_kept": 0, "needs_owner": 0}
    for row in rows:
        counts[row["outcome"]] = counts.get(row["outcome"], 0) + 1
    return {"counts": counts, "rows": list(rows)}


def _auto(name, target, target_type, **kw) -> dict:
    return _row(name, "auto_library_tag", target=target,
                target_type=target_type, **kw)


def _fallback(name, target, fallback, **kw) -> dict:
    return _row(name, "specialty_not_tag", target=target,
                target_type="specialty", fallback=fallback, **kw)


def _mark(name, **kw) -> dict:
    return _row(name, "clinic_mark_kept", target=name,
                target_type="subspecialty (Fixture only, unchanged)", **kw)


# The fictional map: Sleep + Pulm/Pulmonology share keys with vocabulary
# spellings; PT is a specialty-not-tag row; the mark is the clinic's own.
MAP_ROWS = (_auto("Sleep", "Sleep Medicine", "subspecialty"),
            _auto("Pulm", "Pulmonology", "subspecialty"),
            _auto("Pulmonology", "Pulmonology", "subspecialty"),
            _fallback("PT", "Physical Therapy", "Physical Therapy (service)"),
            _mark("Fixture Kept Mark"))


def _org(db_session, name="Fixture Catchup Clinic", slug="fixture-catchup-clinic",
         **kw) -> Organization:
    purpose = kw.pop("purpose", "clinic")
    org = Organization(name=name, slug=slug, **kw)
    if purpose in ("demo", "scan"):  # these searched the widened names, as a granted clinic does
        turn_on_specialty_links(org)
    db_session.add(org)
    db_session.flush()
    return org


def _catalog(db_session, org, name) -> Subspecialty:
    row = Subspecialty(org_id=org.id, name=name)
    db_session.add(row)
    db_session.flush()
    return row


def _office(db_session, org, provider, sub="", *, specialty="",
            closed=False) -> Office:
    office = Office(org_id=org.id, provider_name=provider,
                    specialty=specialty, subspecialty=sub, is_closed=closed)
    db_session.add(office)
    db_session.flush()
    return office


def _link_catalog(db_session, office, sub_row) -> None:
    db_session.add(OfficeSubspecialty(office_id=office.id,
                                     subspecialty_id=sub_row.id))
    db_session.flush()


def _clinic(db_session):
    """A held clinic: both/text-only/link-only/closed holders, a specialty
    trap, a fallback holder, a mark, a kept-as-text office and a
    not-in-the-map office. No tag rows: the tool creates them."""
    org = _org(db_session)
    sleep_row = _catalog(db_session, org, "Sleep Medicine")
    pulm_row = _catalog(db_session, org, "Pulmonology")
    _catalog(db_session, org, "Fixture Kept Mark")
    offices = {}
    offices["both"] = _office(db_session, org, "Both Office", "Sleep")
    _link_catalog(db_session, offices["both"], sleep_row)
    offices["text_only"] = _office(db_session, org, "Text Only Office", "Pulm")
    offices["link_only"] = _office(db_session, org, "Link Only Office")
    _link_catalog(db_session, offices["link_only"], pulm_row)
    offices["closed"] = _office(db_session, org, "Closed Office", "Sleep",
                                closed=True)
    offices["trap"] = _office(db_session, org, "Trap Office",
                              specialty="Sleep Medicine")
    offices["fallback"] = _office(db_session, org, "Fallback Office", "PT")
    offices["mark"] = _office(db_session, org, "Mark Office",
                              "Fixture Kept Mark")
    offices["kept"] = _office(db_session, org, "Kept Office", "Zebra Therapy")
    offices["vocab"] = _office(db_session, org, "Vocab Office",
                               "Dental Sleep Med")
    offices["pulm2"] = _office(db_session, org, "Pulmonology Office",
                               "Pulmonology")
    db_session.commit()
    return org, offices


def _tags(db_session, org):
    return db_session.query(Tag).filter(Tag.org_id == org.id).all()


def _links(db_session, org):
    return db_session.query(OfficeTag).filter(OfficeTag.org_id == org.id).all()


def _counts(db_session, org):
    """Row counts of every tag table for the org, plus the switch."""
    return {
        "tags": db_session.query(Tag).filter(Tag.org_id == org.id).count(),
        "office_tags": db_session.query(OfficeTag).filter(
            OfficeTag.org_id == org.id).count(),
        "provider_tags": db_session.query(ProviderTag).filter(
            ProviderTag.org_id == org.id).count(),
        "practice_tags": db_session.query(PracticeTag).filter(
            PracticeTag.org_id == org.id).count(),
        "facility_tags": db_session.query(FacilityTag).filter(
            FacilityTag.org_id == org.id).count(),
        "group_tags": db_session.query(GroupTag).filter(
            GroupTag.org_id == org.id).count(),
        "switch": db_session.get(Organization, org.id).typed_tags,
    }


# --- org guards ------------------------------------------------------------


def test_org_is_required(db_session):
    with pytest.raises(B.Refused, match="--org"):
        B.backfill_db(db_session, org_id=None, map_data=_map(*MAP_ROWS),
                      out=lambda line: None)


def test_unknown_org_is_refused(db_session):
    with pytest.raises(B.Refused, match="unknown organisation"):
        B.backfill_db(db_session, org_id="no-such-org", map_data=_map(*MAP_ROWS),
                      out=lambda line: None)


def test_core_is_refused(db_session):
    core = _org(db_session, "Fixture Core", "fixture-core", kind="core")
    db_session.commit()
    with pytest.raises(B.Refused, match="core"):
        B.backfill_db(db_session, org_id=core.id, map_data=_map(*MAP_ROWS),
                      out=lambda line: None)


def test_release1_org_is_refused(db_session):
    r1 = _org(db_session, "Fixture R1 Clinic", "fixture-r1-clinic", purpose="demo")
    db_session.commit()
    with pytest.raises(B.Refused, match="Release 1"):
        B.backfill_db(db_session, org_id=r1.id, map_data=_map(*MAP_ROWS),
                      out=lambda line: None)


# --- the real key set ------------------------------------------------------


def test_fixture_maps_use_the_real_key_set():
    """Every fixture row carries exactly the map's key set (fictional
    values): the tool reads the map's own name field, never an invented one."""
    for row in MAP_ROWS:
        assert set(row) == set(B.MAP_ROW_KEYS)


# --- map-shape guards -------------------------------------------------------


def test_bad_outcome_is_refused(db_session):
    org, _ = _clinic(db_session)
    bad = _map(*MAP_ROWS, _row("Mystery", "needs_owner"))
    with pytest.raises(B.Refused, match="unknown outcome"):
        B.backfill_db(db_session, org_id=org.id, map_data=bad,
                      out=lambda line: None)


def test_open_items_are_refused(db_session):
    org, _ = _clinic(db_session)
    for key in ("recommendation", "unclear_because"):
        row = _auto("Sleep", "Sleep Medicine", "subspecialty")
        row[key] = "not decided yet"
        rows = [row if r["clinic_name"] == "Sleep" else r
                for r in MAP_ROWS]
        with pytest.raises(B.Refused, match="still open"):
            B.backfill_db(db_session, org_id=org.id, map_data=_map(*rows),
                          out=lambda line: None)
    bad = _map(*MAP_ROWS)
    bad["counts"]["needs_owner"] = 1
    with pytest.raises(B.Refused, match="owner"):
        B.backfill_db(db_session, org_id=org.id, map_data=bad,
                      out=lambda line: None)


def test_counts_must_match_the_rows(db_session):
    org, _ = _clinic(db_session)
    bad = _map(*MAP_ROWS)
    bad["counts"]["auto_library_tag"] = 1
    with pytest.raises(B.Refused, match="counts block"):
        B.backfill_db(db_session, org_id=org.id, map_data=bad,
                      out=lambda line: None)


def test_duplicate_names_are_refused(db_session):
    org, _ = _clinic(db_session)
    bad = _map(*MAP_ROWS, _auto("sleep ", "Sleep Medicine", "subspecialty"))
    with pytest.raises(B.Refused, match="twice"):
        B.backfill_db(db_session, org_id=org.id, map_data=bad,
                      out=lambda line: None)


def test_row_without_a_name_is_refused(db_session):
    org, _ = _clinic(db_session)
    bad = _map(*MAP_ROWS)
    nameless = _auto("Sleep", "Sleep Medicine", "subspecialty")
    del nameless["clinic_name"]
    bad["rows"].append(nameless)
    bad["counts"]["auto_library_tag"] += 1
    with pytest.raises(B.Refused, match="has no name"):
        B.backfill_db(db_session, org_id=org.id, map_data=bad,
                      out=lambda line: None)


def test_unreadable_map_is_refused():
    with pytest.raises(B.Refused, match="cannot read"):
        B.load_map("/no/such/map.json")


# --- per outcome ----------------------------------------------------------


def test_auto_row_must_match_target_and_type(db_session):
    """An auto row whose (target, target_type) disagrees with resolve_name
    is refused -- the check compares both, not just resolvability."""
    org, _ = _clinic(db_session)
    bad = _map(_auto("Sleep", "Wrong Name", "service"))
    with pytest.raises(B.Refused, match="disagrees with the vocabulary"):
        B.backfill_db(db_session, org_id=org.id, map_data=bad,
                      out=lambda line: None)


def test_auto_row_unknown_to_the_vocabulary_is_refused(db_session):
    org, _ = _clinic(db_session)
    bad = _map(_auto("Quill Unknown Spelling", "Quill Unknown Spelling",
                     "service"))
    with pytest.raises(B.Refused, match="disagrees with the vocabulary"):
        B.backfill_db(db_session, org_id=org.id, map_data=bad,
                      out=lambda line: None)


def test_fallback_row_must_match_the_parsed_label(db_session):
    """A specialty-not-tag row is checked against its parsed
    `library_fallback_tag` "Name (type)" -- the JSON `target_type`
    (`specialty`) is NOT compared."""
    org, _ = _clinic(db_session)
    bad = _map(_fallback("PT", "Physical Therapy",
                         "Wrong Name (service)"))
    with pytest.raises(B.Refused, match="disagrees with the vocabulary"):
        B.backfill_db(db_session, org_id=org.id, map_data=bad,
                      out=lambda line: None)


def test_fallback_row_with_no_parsable_label_is_refused(db_session):
    org, _ = _clinic(db_session)
    bad = _map(_fallback("PT", "Physical Therapy", "not a label"))
    with pytest.raises(B.Refused, match="disagrees with the vocabulary"):
        B.backfill_db(db_session, org_id=org.id, map_data=bad,
                      out=lambda line: None)


def test_mark_row_must_miss_the_vocabulary(db_session):
    """A clinic-mark row whose name the vocabulary knows is refused -- marks
    are the clinic's own, outside the shared list."""
    org, _ = _clinic(db_session)
    bad = _map(_mark("Sleep"))
    with pytest.raises(B.Refused, match="disagrees with the vocabulary"):
        B.backfill_db(db_session, org_id=org.id, map_data=bad,
                      out=lambda line: None)


def test_mismatches_are_collected_and_listed_once(db_session):
    org, _ = _clinic(db_session)
    bad = _map(_auto("Sleep", "Wrong Name", "service"),
               _fallback("PT", "Physical Therapy", "Wrong Name (service)"),
               _mark("Pulm"))
    with pytest.raises(B.Refused, match="disagrees with the vocabulary") as exc:
        B.backfill_db(db_session, org_id=org.id, map_data=bad,
                      out=lambda line: None)
    assert "Sleep" in str(exc.value) and "PT" in str(exc.value) \
        and "Pulm" in str(exc.value)


def test_mismatch_refusal_changes_nothing(db_session):
    org, _ = _clinic(db_session)
    before = _counts(db_session, org)
    bad = _map(_auto("Sleep", "Wrong Name", "service"))
    with pytest.raises(B.Refused):
        B.backfill_db(db_session, org_id=org.id, map_data=bad,
                      out=lambda line: None)
    assert _counts(db_session, org) == before


# --- execute: tags, links, the switch ------------------------------------------------

EXPECTED_TAGS = {
    # vocab_key or (mark name): (name, type, key, abbreviation, sub link?)
    "subspecialty:sleep-medicine": ("Sleep Medicine", "subspecialty"),
    "subspecialty:pulmonology": ("Pulmonology", "subspecialty"),
    "service:physical-therapy": ("Physical Therapy", "service"),
    "subspecialty:dental-sleep-medicine": ("Dental Sleep Medicine",
                                           "subspecialty"),
}


def test_execute_writes_library_rows_links_and_switch(tmp_path, db_session):
    org, offices = _clinic(db_session)
    texts_before = {o.provider_name: (o.subspecialty, o.specialty,
                                      o.updated_at)
                    for o in db_session.query(Office).filter(
                        Office.org_id == org.id).all()}
    catalog_before = sorted(
        (r.name, r.is_active) for r in db_session.query(Subspecialty).filter(
            Subspecialty.org_id == org.id).all())
    links_before = sorted(
        (r.office_id, r.subspecialty_id)
        for r in db_session.query(OfficeSubspecialty).join(
            Office, Office.id == OfficeSubspecialty.office_id).filter(
                Office.org_id == org.id).all())
    ledger = str(tmp_path / "run.json")
    result = B.backfill_db(db_session, org_id=org.id, map_data=_map(*MAP_ROWS),
                           execute=True, ledger_path=ledger,
                           out=lambda line: None)
    assert result["changed"] is True
    assert db_session.get(Organization, org.id).typed_tags is True
    by_key = {t.vocab_key: t for t in _tags(db_session, org)
              if t.vocab_key is not None}
    assert set(by_key) == set(EXPECTED_TAGS)
    for key, (name, kind) in EXPECTED_TAGS.items():
        tag = by_key[key]
        # The fallback tag carries the vocabulary's short form; the
        # others have none.
        want_abbr = "PT" if key == "service:physical-therapy" else ""
        assert (tag.name, tag.tag_type, tag.abbreviation,
                tag.subspecialty_id, tag.is_active) == (name, kind, want_abbr,
                                                       None, True)
    linked = {(l.office_id, l.tag_id) for l in _links(db_session, org)}
    sleep, pulm = by_key["subspecialty:sleep-medicine"].id, \
        by_key["subspecialty:pulmonology"].id
    dental = by_key["subspecialty:dental-sleep-medicine"].id
    fallback = by_key["service:physical-therapy"].id
    marks = [t for t in _tags(db_session, org) if t.vocab_key is None]
    assert len(marks) == 1 and marks[0].name == "Fixture Kept Mark"
    office_ids = {o.provider_name: o.id for o in
                  db_session.query(Office).filter(Office.org_id == org.id).all()}
    # One tag per key: Pulm + Pulmonology share one tag, offices unioned.
    assert linked == {
        (office_ids["Both Office"], sleep),
        (office_ids["Closed Office"], sleep),
        (office_ids["Text Only Office"], pulm),
        (office_ids["Link Only Office"], pulm),
        (office_ids["Pulmonology Office"], pulm),
        (office_ids["Fallback Office"], fallback),
        (office_ids["Mark Office"], marks[0].id),
        (office_ids["Vocab Office"], dental),
    }
    # The specialty trap and the kept-as-text office stay unlinked.
    assert all(office != office_ids["Trap Office"] for office, _ in linked)
    assert all(office != office_ids["Kept Office"] for office, _ in linked)
    # Nothing else written: text, specialty, catalog, links, updated_at.
    for office in db_session.query(Office).filter(Office.org_id == org.id).all():
        assert (office.subspecialty, office.specialty, office.updated_at) == \
            texts_before[office.provider_name]
    assert sorted((r.name, r.is_active)
                  for r in db_session.query(Subspecialty).filter(
                      Subspecialty.org_id == org.id).all()) == catalog_before
    assert sorted((r.office_id, r.subspecialty_id)
                  for r in db_session.query(OfficeSubspecialty).join(
                      Office, Office.id == OfficeSubspecialty.office_id).filter(
                          Office.org_id == org.id).all()) == links_before


def test_fallback_tag_is_a_real_library_tag(tmp_path, db_session):
    """a specialty-not-tag row creates its fallback library tag (canonical
    name, kind and key from resolve_name) and links its holders."""
    org, offices = _clinic(db_session)
    B.backfill_db(db_session, org_id=org.id, map_data=_map(*MAP_ROWS),
                  execute=True, ledger_path=str(tmp_path / "run.json"),
                  out=lambda line: None)
    tag = next(t for t in _tags(db_session, org)
               if t.vocab_key == "service:physical-therapy")
    assert (tag.name, tag.tag_type, tag.abbreviation, tag.subspecialty_id) == \
        ("Physical Therapy", "service", "PT", None)
    assert (offices["fallback"].id, tag.id) in \
        {(l.office_id, l.tag_id) for l in _links(db_session, org)}


def test_mark_is_created_with_type_subspecialty(tmp_path, db_session):
    """no pre-made tag; the mark is created with tag_type='subspecialty'
    (never the JSON string), vocab_key NULL, abbreviation '', and
    subspecialty_id pointing at the org's same-named catalog row."""
    org, offices = _clinic(db_session)
    B.backfill_db(db_session, org_id=org.id, map_data=_map(*MAP_ROWS),
                  execute=True, ledger_path=str(tmp_path / "run.json"),
                  out=lambda line: None)
    marks = [t for t in _tags(db_session, org) if t.name == "Fixture Kept Mark"]
    assert len(marks) == 1
    mark = marks[0]
    catalog = db_session.query(Subspecialty).filter(
        Subspecialty.org_id == org.id,
        Subspecialty.name == "Fixture Kept Mark").one()
    assert (mark.tag_type, mark.vocab_key, mark.abbreviation,
            mark.subspecialty_id) == ("subspecialty", None, "", catalog.id)
    assert (offices["mark"].id, mark.id) in \
        {(l.office_id, l.tag_id) for l in _links(db_session, org)}


def test_mark_without_a_unique_catalog_row_has_no_link_id(db_session):
    """two same-named catalog rows -> subspecialty_id NULL (else ambiguous)."""
    org = _org(db_session)
    _catalog(db_session, org, "Fixture Kept Mark")
    _catalog(db_session, org, "Fixture Kept Mark")
    _office(db_session, org, "Mark Office", "Fixture Kept Mark")
    db_session.commit()
    B.backfill_db(db_session, org_id=org.id, map_data=_map(_mark("Fixture Kept Mark")),
                  execute=True, out=lambda line: None)
    (mark,) = [t for t in _tags(db_session, org)
               if t.name == "Fixture Kept Mark"]
    assert mark.tag_type == "subspecialty" and mark.subspecialty_id is None


def test_specialty_text_never_links_and_catalog_does(db_session):
    """source names are subspecialty tokens + office_subspecialties names.
    `Office.specialty` equalling a tag name links nothing; a catalog-only
    (link-only) office is linked."""
    org, offices = _clinic(db_session)
    B.backfill_db(db_session, org_id=org.id, map_data=_map(*MAP_ROWS),
                  execute=True, out=lambda line: None)
    linked_offices = {l.office_id for l in _links(db_session, org)}
    assert offices["trap"].id not in linked_offices
    assert offices["link_only"].id in linked_offices


def test_only_the_named_org_is_touched(db_session):
    org, _ = _clinic(db_session)
    other = _org(db_session, "Fixture Other Clinic", "fixture-other-clinic")
    _office(db_session, other, "Other Sleep Office", "Sleep")
    db_session.commit()
    B.backfill_db(db_session, org_id=org.id, map_data=_map(*MAP_ROWS),
                  execute=True, out=lambda line: None)
    assert _tags(db_session, other) == []
    assert _links(db_session, other) == []
    assert db_session.get(Organization, other.id).typed_tags is False


# --- switch off with visible rows -------------------------------------------


def _tag_row(db_session, org, name="Stale Tag"):
    db_session.add(Tag(org_id=org.id, name=name, tag_type="service"))
    db_session.flush()


def _r5_cases():
    return ["tags", "office_tags", "provider_tags", "practice_tags",
            "facility_tags", "group_tags"]


@pytest.mark.parametrize("table", _r5_cases())
def test_rows_visible_while_the_switch_is_off_are_refused(db_session, table):
    org, offices = _clinic(db_session)
    office = offices["both"]
    tag = Tag(org_id=org.id, name="Stale Tag", tag_type="service")
    db_session.add(tag)
    db_session.flush()
    if table == "office_tags":
        db_session.add(OfficeTag(org_id=org.id, office_id=office.id,
                                tag_id=tag.id))
    elif table == "provider_tags":
        person = Provider(org_id=org.id, full_name="Fixture Person")
        db_session.add(person)
        db_session.flush()
        db_session.add(ProviderTag(org_id=org.id, provider_id=person.id,
                                  tag_id=tag.id))
    elif table == "practice_tags":
        group = DirectoryGroup(org_id=org.id, name="Fixture Group")
        db_session.add(group)
        db_session.flush()
        practice = Practice(org_id=org.id, group_id=group.id,
                            name="Fixture Practice")
        db_session.add(practice)
        db_session.flush()
        db_session.add(PracticeTag(org_id=org.id, practice_id=practice.id,
                                  tag_id=tag.id))
    elif table == "facility_tags":
        group = DirectoryGroup(org_id=org.id, name="Fixture Group")
        db_session.add(group)
        db_session.flush()
        place = Facility(org_id=org.id, group_id=group.id, name="Fixture Place")
        db_session.add(place)
        db_session.flush()
        db_session.add(FacilityTag(org_id=org.id, facility_id=place.id,
                                  tag_id=tag.id))
    elif table == "group_tags":
        group = DirectoryGroup(org_id=org.id, name="Fixture Group")
        db_session.add(group)
        db_session.flush()
        db_session.add(GroupTag(org_id=org.id, group_id=group.id,
                               tag_id=tag.id))
    db_session.commit()
    before = _counts(db_session, org)
    with pytest.raises(B.Refused, match="unknown tag rows"):
        B.backfill_db(db_session, org_id=org.id, map_data=_map(*MAP_ROWS),
                      out=lambda line: None)
    assert _counts(db_session, org) == before


# --- the printed list --------------------------------------------------------------


def _run_lines(db_session, org, **kw):
    lines: list[str] = []
    result = B.backfill_db(db_session, org_id=org.id, map_data=_map(*MAP_ROWS),
                           out=lines.append, db_label="SQLite (tests)", **kw)
    return result, lines


def _expected_printed(db_session, org, mode):
    offices = {o.provider_name: o.id for o in
               db_session.query(Office).filter(Office.org_id == org.id).all()}
    both, closed = offices["Both Office"], offices["Closed Office"]
    text_only, link_only = offices["Text Only Office"], offices["Link Only Office"]
    pulm2, fallback = offices["Pulmonology Office"], offices["Fallback Office"]
    mark, vocab = offices["Mark Office"], offices["Vocab Office"]
    return [
        "Database: SQLite (tests)",
        f"Org: Fixture Catchup Clinic ({org.id})",
        f"Map: {B._map_sha256(_map(*MAP_ROWS))}",
        f"Vocabulary: {B._vocabulary_sha256()}",
        mode,
        "Pulmonology (subspecialty) \u2190 \"Pulm\" [map: fictional basis], "
        f"\"Pulmonology\" [map: fictional basis]: 3 offices (text 2, links 1, "
        f"both 0, text-only 2, link-only 1; closed 0) "
        f"ids {text_only}, {link_only}, {pulm2}",
        "Sleep Medicine (subspecialty) \u2190 \"Sleep\" [map: fictional basis], "
        "\"Sleep Medicine\" [auto (vocabulary), not in the map]: "
        f"2 offices (text 2, links 1, both 1, text-only 1, link-only 0; "
        f"closed 1) ids {both}, {closed}",
        "Dental Sleep Medicine (subspecialty) \u2190 \"Dental Sleep Med\" "
        "[auto (vocabulary), not in the map]: "
        f"1 office (text 1, links 0, both 0, text-only 1, link-only 0; "
        f"closed 0) ids {vocab}",
        "Fixture Kept Mark (subspecialty) \u2190 \"Fixture Kept Mark\" "
        "[map: fictional basis]: "
        f"1 office (text 1, links 0, both 0, text-only 1, link-only 0; "
        f"closed 0) ids {mark}",
        "Physical Therapy (service) \u2190 \"PT\" [map: fictional basis]: "
        f"1 office (text 1, links 0, both 0, text-only 1, link-only 0; "
        f"closed 0) ids {fallback}; labelled now as "
        "Physical Therapy (service); real specialty links when Release 1 "
        "is switched on for this clinic",
        "Tags: 0 \u2192 5 (service 1, subspecialty 4)",
        "Office tags: 0 \u2192 8",
        "Offices touched: 8",
        "Not in the map: \"Dental Sleep Med\", \"Sleep Medicine\"",
        "Kept as text only: \"Zebra Therapy\"",
        "Switch: false \u2192 true",
        "text unchanged (10 offices), catalog unchanged (3 rows)",
    ]


def test_printed_list_matches_the_documented_format(db_session):
    """Header, per-tag lines (offices descending), totals, both lists, switch,
    text/catalog lines."""
    org, _ = _clinic(db_session)
    _, lines = _run_lines(db_session, org, execute=True,
                          ledger_path=None)
    assert lines == _expected_printed(db_session, org, "EXECUTE")


def test_verbose_prints_office_lines(db_session):
    org, _ = _clinic(db_session)
    _, lines = _run_lines(db_session, org, execute=True, verbose=True)
    offices = {o.provider_name: o for o in
               db_session.query(Office).filter(Office.org_id == org.id).all()}
    by_tag = {}
    for tag in _tags(db_session, org):
        by_tag[tag.id] = f"{tag.name} ({tag.tag_type})"
    office_lines = [line for line in lines if line.startswith("office #")]
    assert len(office_lines) == 8
    both = offices["Both Office"]
    assert office_lines[0] == \
        f"office #{both.id} \"Both Office\": tags [] \u2192 " \
        "[Sleep Medicine (subspecialty)]"
    assert all(line.startswith("office #") for line in office_lines)
    assert lines[-1] == "text unchanged (10 offices), catalog unchanged (3 rows)"


# --- dry run: changes nothing ------------------------------------------------------------

def test_dry_run_changes_nothing_and_prints_the_list(db_session):
    org, _ = _clinic(db_session)
    before = _counts(db_session, org)
    result, lines = _run_lines(db_session, org, execute=False)
    assert result["changed"] is False
    assert _counts(db_session, org) == before
    assert lines == _expected_printed(db_session, org, "DRY RUN")


def test_dry_run_writes_no_ledger_unless_asked(tmp_path, db_session):
    org, _ = _clinic(db_session)
    _run_lines(db_session, org, execute=False)
    assert list(tmp_path.glob("*.json")) == []
    ledger = str(tmp_path / "dry.json")
    B.backfill_db(db_session, org_id=org.id, map_data=_map(*MAP_ROWS),
                  execute=False, ledger_path=ledger,
                  out=lambda line: None)
    payload = json.loads(Path(ledger).read_text(encoding="utf-8"))
    assert payload["tool"] == "backfill_clinic_tags"
    assert payload["dry_run"] is True
    with pytest.raises(B.Refused, match="dry run"):
        B.undo_db(db_session, payload, out=lambda line: None)


def test_dry_run_issues_no_insert(tmp_path):
    """the dry run computes its plan without add/flush (a statement
    listener sees no INSERT)."""
    from sqlalchemy import create_engine, event
    from sqlalchemy.orm import sessionmaker

    from app.db import Base
    engine = create_engine(f"sqlite:///{tmp_path}/dry.db")
    create_schema(engine)
    session = sessionmaker(bind=engine)()
    org, _ = _clinic(session)
    org_id = org.id
    session.close()
    seen: list[str] = []

    @event.listens_for(engine, "before_cursor_execute")
    def _watch(conn, cursor, statement, parameters, context, executemany):
        if statement.strip().upper().startswith("INSERT"):
            seen.append(statement)

    session = sessionmaker(bind=engine)()
    try:
        B.backfill_db(session, org_id=org_id, map_data=_map(*MAP_ROWS),
                      execute=False, out=lambda line: None)
    finally:
        session.close()
    assert seen == []


# --- execute, the ledger, guards -------------------------------------------------


def test_execute_ledger_has_the_documented_shape(tmp_path, db_session):
    org, _ = _clinic(db_session)
    ledger = str(tmp_path / "run.json")
    B.backfill_db(db_session, org_id=org.id, map_data=_map(*MAP_ROWS),
                  execute=True, ledger_path=ledger,
                  out=lambda line: None)
    payload = json.loads(Path(ledger).read_text(encoding="utf-8"))
    assert payload["tool"] == "backfill_clinic_tags"
    assert payload["dry_run"] is False
    assert payload["complete"] is True
    assert payload["org_id"] == org.id
    assert payload["map_sha256"] == B._map_sha256(_map(*MAP_ROWS))
    assert payload["vocabulary_sha256"] == B._vocabulary_sha256()
    assert payload["switch_before"] is False
    assert payload["switch_after"] is True
    assert "generated_utc" in payload
    tags = {t["name"]: t for t in payload["added_tags"]}
    assert set(tags) == {"Sleep Medicine", "Pulmonology", "Physical Therapy",
                         "Dental Sleep Medicine", "Fixture Kept Mark"}
    for entry in payload["added_tags"]:
        assert set(entry) == {"id", "name", "tag_type", "vocab_key",
                              "subspecialty_id"}
    assert tags["Fixture Kept Mark"]["tag_type"] == "subspecialty"
    assert tags["Fixture Kept Mark"]["vocab_key"] is None
    assert len(payload["added_office_tags"]) == 8
    for entry in payload["added_office_tags"]:
        assert set(entry) == {"office_id", "tag_id"}


def test_crash_between_commit_and_close_leaves_a_full_undoable_ledger(
        tmp_path, db_session, monkeypatch):
    """rows are built and flushed BEFORE the complete:false ledger is
    written, so a failure after the commit still undoes everything."""
    org, offices = _clinic(db_session)
    ledger = str(tmp_path / "run.json")

    def _boom(*args, **kw):
        raise RuntimeError("killed between commit and close")

    monkeypatch.setattr(B, "_close_ledger", _boom)
    with pytest.raises(RuntimeError, match="killed"):
        B.backfill_db(db_session, org_id=org.id, map_data=_map(*MAP_ROWS),
                      execute=True, ledger_path=ledger,
                      out=lambda line: None)
    payload = json.loads(Path(ledger).read_text(encoding="utf-8"))
    assert payload["complete"] is False
    assert len(payload["added_tags"]) == 5
    assert len(payload["added_office_tags"]) == 8
    assert db_session.get(Organization, org.id).typed_tags is True
    undone = B.undo_db(db_session, payload, out=lambda line: None)
    assert undone["tags"] == 5 and undone["links"] == 8
    assert db_session.get(Organization, org.id).typed_tags is False
    assert _tags(db_session, org) == [] and _links(db_session, org) == []


def test_pg_guard_runs_on_the_run_the_undo_and_the_rerun(
        tmp_path, db_session, monkeypatch):
    """the Postgres guards (lock/statement timeouts, advisory lock) run
    first on every Postgres path; a no-op elsewhere (these tests)."""
    calls: list[str] = []
    real = B._pg_guard
    monkeypatch.setattr(B, "_pg_guard",
                        lambda db, lock_key=B.TOOL: calls.append(lock_key)
                        or real(db, lock_key))
    org, _ = _clinic(db_session)
    ledger = str(tmp_path / "run.json")
    B.backfill_db(db_session, org_id=org.id, map_data=_map(*MAP_ROWS),
                  execute=True, ledger_path=ledger, out=lambda line: None)
    B.backfill_db(db_session, org_id=org.id, map_data=_map(*MAP_ROWS),
                  execute=True, out=lambda line: None)
    payload = json.loads(Path(ledger).read_text(encoding="utf-8"))
    B.undo_db(db_session, payload, out=lambda line: None)
    assert calls == [B.TOOL, B.TOOL, B.TOOL]


# --- undo ------------------------------------------------------------------------------


def _run(db_session, org, ledger):
    return B.backfill_db(db_session, org_id=org.id, map_data=_map(*MAP_ROWS),
                         execute=True, ledger_path=ledger,
                         out=lambda line: None)


def _ledger(ledger):
    return json.loads(Path(ledger).read_text(encoding="utf-8"))


def test_undo_restores_rows_and_switch_exactly(tmp_path, db_session):
    org, _ = _clinic(db_session)
    before = _counts(db_session, org)
    ledger = str(tmp_path / "run.json")
    _run(db_session, org, ledger)
    undone = B.undo_db(db_session, _ledger(ledger), out=lambda line: None)
    assert undone == {"tags": 5, "links": 8}
    assert _counts(db_session, org) == before


def test_undo_removes_links_made_since_and_counts_them(tmp_path, db_session,
                                                       capsys):
    """A link added since (by a save) is removed and counted, not refused."""
    org, offices = _clinic(db_session)
    ledger = str(tmp_path / "run.json")
    _run(db_session, org, ledger)
    tag = next(t for t in _tags(db_session, org)
               if t.vocab_key == "subspecialty:sleep-medicine")
    db_session.add(OfficeTag(org_id=org.id, office_id=offices["kept"].id,
                             tag_id=tag.id))
    db_session.commit()
    B.undo_db(db_session, _ledger(ledger), out=print)
    out = capsys.readouterr().out
    assert "made by the tool: 8, made since by saves: 1" in out
    assert _tags(db_session, org) == [] and _links(db_session, org) == []
    assert db_session.get(Organization, org.id).typed_tags is False


def test_undo_counts_tags_made_since(tmp_path, db_session, capsys):
    org, offices = _clinic(db_session)
    ledger = str(tmp_path / "run.json")
    _run(db_session, org, ledger)
    extra = Tag(org_id=org.id, name="Save Made Tag", tag_type="service")
    db_session.add(extra)
    db_session.flush()
    db_session.add(OfficeTag(org_id=org.id, office_id=offices["kept"].id,
                             tag_id=extra.id))
    db_session.commit()
    out_lines: list[str] = []
    B.undo_db(db_session, _ledger(ledger), out=out_lines.append)
    assert any("tags ledgered: 5, made since: 1" in line
               for line in out_lines)


def test_undo_counts_links_gone_with_deleted_offices(tmp_path, db_session,
                                                     capsys):
    org, offices = _clinic(db_session)
    ledger = str(tmp_path / "run.json")
    _run(db_session, org, ledger)
    db_session.delete(offices["mark"])
    db_session.commit()
    B.undo_db(db_session, _ledger(ledger), out=print)
    assert "gone with deleted offices: 1" in capsys.readouterr().out
    assert _tags(db_session, org) == [] and _links(db_session, org) == []
    assert db_session.get(Organization, org.id).typed_tags is False


def test_undo_refuses_a_provider_tag(tmp_path, db_session):
    """any provider/practice/facility/group tag row of the org refuses
    the undo, changing nothing."""
    org, _ = _clinic(db_session)
    ledger = str(tmp_path / "run.json")
    _run(db_session, org, ledger)
    tag = _tags(db_session, org)[0]
    person = Provider(org_id=org.id, full_name="Fixture Person")
    db_session.add(person)
    db_session.flush()
    db_session.add(ProviderTag(org_id=org.id, provider_id=person.id,
                              tag_id=tag.id))
    db_session.commit()
    before = _counts(db_session, org)
    with pytest.raises(B.Refused, match="provider_tags"):
        B.undo_db(db_session, _ledger(ledger), out=lambda line: None)
    assert _counts(db_session, org) == before


def test_undo_refuses_a_sourced_office_tag(tmp_path, db_session):
    org, offices = _clinic(db_session)
    ledger = str(tmp_path / "run.json")
    _run(db_session, org, ledger)
    tag = _tags(db_session, org)[0]
    db_session.add(OfficeTag(org_id=org.id, office_id=offices["kept"].id,
                             tag_id=tag.id, source_url="https://example.org/x",
                             source_class="news"))
    db_session.commit()
    before = _counts(db_session, org)
    with pytest.raises(B.Refused, match="source"):
        B.undo_db(db_session, _ledger(ledger), out=lambda line: None)
    assert _counts(db_session, org) == before


def test_undo_refuses_a_foreign_ledger(tmp_path, db_session):
    org, _ = _clinic(db_session)
    ledger = str(tmp_path / "run.json")
    _run(db_session, org, ledger)
    other = _org(db_session, "Fixture Other Clinic", "fixture-other-clinic")
    db_session.commit()
    with pytest.raises(B.Refused, match="another organisation"):
        B.undo_db(db_session, _ledger(ledger), out=lambda line: None,
                  expected_org_id=other.id)


def test_undo_refuses_while_the_switch_is_off(tmp_path, db_session):
    org, _ = _clinic(db_session)
    ledger = str(tmp_path / "run.json")
    _run(db_session, org, ledger)
    payload = _ledger(ledger)
    B.undo_db(db_session, payload, out=lambda line: None)
    with pytest.raises(B.Refused, match="already off"):
        B.undo_db(db_session, payload, out=lambda line: None)


def test_undo_refuses_a_foreign_tool_ledger(db_session):
    with pytest.raises(B.Refused, match="not a backfill_clinic_tags ledger"):
        B.undo_db(db_session, {"tool": "backfill_specialty_links"},
                  out=lambda line: None)


# --- re-run ------------------------------------------------------------------------------

def _file_db(tmp_path, name="rerun.db"):
    """A file-backed SQLite clinic database (for through-main exit codes)."""
    from sqlalchemy import create_engine
    from sqlalchemy.orm import sessionmaker

    from app.db import Base
    path = tmp_path / name
    engine = create_engine(f"sqlite:///{path}")
    create_schema(engine)
    session = sessionmaker(bind=engine)()
    org, _ = _clinic(session)
    org_id = org.id
    session.close()
    engine.dispose()
    map_path = tmp_path / "map.json"
    map_path.write_text(json.dumps(_map(*MAP_ROWS)), encoding="utf-8")
    return str(path), str(org_id), str(map_path)


def _main_db_counts(db_url, org_id):
    from sqlalchemy import create_engine
    from sqlalchemy.orm import sessionmaker
    engine = create_engine(db_url)
    session = sessionmaker(bind=engine)()
    try:
        org = session.get(Organization, org_id)
        return (session.query(Tag).filter(Tag.org_id == org_id).count(),
                session.query(OfficeTag).filter(
                    OfficeTag.org_id == org_id).count(),
                org.typed_tags)
    finally:
        session.close()
        engine.dispose()


def test_rerun_while_on_writes_nothing_and_exits_zero(tmp_path, capsys):
    db_path, org_id, map_path = _file_db(tmp_path)
    url = f"sqlite:///{db_path}"
    ledger_dir = tmp_path / "ledgers"
    ledger_dir.mkdir()
    assert B.main(["--db-url", url, "--map", map_path, "--org", org_id,
                   "--execute", "--ledger-dir", str(ledger_dir)]) == 0
    capsys.readouterr()
    before = _main_db_counts(url, org_id)
    assert B.main(["--db-url", url, "--map", map_path, "--org", org_id,
                   "--execute", "--ledger-dir", str(ledger_dir)]) == 0
    out = capsys.readouterr().out
    assert "already on:" in out and "nothing to do" in out
    assert _main_db_counts(url, org_id) == before


def test_rerun_with_drift_exits_3_and_writes_nothing(tmp_path, capsys):
    db_path, org_id, map_path = _file_db(tmp_path)
    url = f"sqlite:///{db_path}"
    ledger_dir = tmp_path / "ledgers"
    ledger_dir.mkdir()
    assert B.main(["--db-url", url, "--map", map_path, "--org", org_id,
                   "--execute", "--ledger-dir", str(ledger_dir)]) == 0
    capsys.readouterr()
    from sqlalchemy import create_engine
    from sqlalchemy.orm import sessionmaker
    engine = create_engine(url)
    session = sessionmaker(bind=engine)()
    try:
        link = session.query(OfficeTag).filter(
            OfficeTag.org_id == org_id).first()
        session.delete(link)
        session.commit()
    finally:
        session.close()
        engine.dispose()
    before = _main_db_counts(url, org_id)
    assert B.main(["--db-url", url, "--map", map_path, "--org", org_id,
                   "--execute", "--ledger-dir", str(ledger_dir)]) == 3
    out = capsys.readouterr().out
    assert "already on:" in out and "drift" in out
    assert _main_db_counts(url, org_id) == before


# --- agreement with sync_office_tags -------------------------------------------------------------------------


def test_catchup_then_sync_is_zero_changes(db_session):
    """After catch-up, sync_office_tags(previous_text=cell) on every office
    changes nothing. Skipped with a reason while sync_office_tags is absent
    from this branch."""
    from app import clinic_tags
    sync = getattr(clinic_tags, "sync_office_tags", None)
    if sync is None:
        pytest.skip("sync_office_tags is absent on this branch "
                    "(the tag-sync code is not merged here); run it where it is present")
    org, _ = _clinic(db_session)
    B.backfill_db(db_session, org_id=org.id, map_data=_map(*MAP_ROWS),
                  execute=True, out=lambda line: None)
    url = str(db_session.get_bind().url)
    assert "sync_office_tags" in dir(clinic_tags)
    changes = 0
    for office in db_session.query(Office).filter(
            Office.org_id == org.id).all():
        if sync(db_session, org.id, office, office.subspecialty):
            changes += 1
    assert changes == 0
    assert url  # the run above used this session's database only


# --- the printed map checksum is the file's sha256 ---------------------------


def test_map_checksum_is_the_sha256_of_the_file_bytes(tmp_path):
    """`shasum -a 256 <file>` matches the printed value: the hash is over the
    file's bytes, whatever its whitespace or key order (fictional map)."""
    import hashlib
    path = tmp_path / "fictional-map.json"
    path.write_text(json.dumps(_map(*MAP_ROWS), indent=3, sort_keys=False)
                    + "\n\n", encoding="utf-8")
    loaded = B.load_map(str(path))
    expected = hashlib.sha256(path.read_bytes()).hexdigest()
    assert B._map_sha256(loaded) == expected
    assert B._map_sha256(loaded) != B._map_sha256(dict(loaded))


# --- CLI guards ------------------------------------------------------------------


def test_cli_master_is_never_accepted(capsys):
    assert B.main(["--db-url", "sqlite:///:memory:", "--master",
                   "--map", "m.json", "--org", "x"]) == 1
    assert "master" in capsys.readouterr().out


def test_cli_execute_needs_a_ledger_dir(capsys):
    assert B.main(["--db-url", "sqlite:///:memory:",
                   "--map", "m.json", "--org", "x", "--execute"]) == 1
    assert "ledger-dir" in capsys.readouterr().out


def test_cli_undo_needs_execute(capsys):
    assert B.main(["--db-url", "sqlite:///:memory:",
                   "--undo-from", "ledger.json"]) == 1
    assert "--execute" in capsys.readouterr().out


def test_cli_map_is_required(capsys):
    assert B.main(["--db-url", "sqlite:///:memory:", "--org", "x"]) == 1
    assert "--map" in capsys.readouterr().out


def test_cli_dry_run_prints_the_unchanged_line_once(tmp_path, capsys):
    """"Dry run. Nothing was changed." is printed once (in main)."""
    db_path, org_id, map_path = _file_db(tmp_path)
    assert B.main(["--db-url", f"sqlite:///{db_path}", "--map", map_path,
                   "--org", org_id]) == 0
    out = capsys.readouterr().out
    assert out.count("Dry run. Nothing was changed.") == 1


def test_cli_dry_run_prints_the_database_line_once(tmp_path, capsys):
    """"Database: ..." is printed once on a dry run and on an execute."""
    db_path, org_id, map_path = _file_db(tmp_path)
    url = f"sqlite:///{db_path}"
    assert B.main(["--db-url", url, "--map", map_path, "--org", org_id]) == 0
    assert capsys.readouterr().out.count("Database:") == 1
    ledger_dir = tmp_path / "ledgers"
    assert B.main(["--db-url", url, "--map", map_path, "--org", org_id,
                   "--execute", "--ledger-dir", str(ledger_dir)]) == 0
    out = capsys.readouterr().out
    assert out.count("Database:") == 1
    ledger = next(ledger_dir.glob("clinic-tags-*.json"))
    assert json.loads(ledger.read_text(encoding="utf-8"))["map_sha256"] == \
        __import__("hashlib").sha256(Path(map_path).read_bytes()).hexdigest()
    assert B.main(["--db-url", url, "--undo-from", str(ledger), "--execute",
                   "--org", org_id]) == 0
    assert capsys.readouterr().out.count("Database:") == 1


def test_cli_rerun_prints_the_database_line_once(tmp_path, capsys):
    """a re-run while the switch is on prints the "Database:" header
    too -- once, like every other path."""
    db_path, org_id, map_path = _file_db(tmp_path)
    url = f"sqlite:///{db_path}"
    ledger_dir = tmp_path / "ledgers"
    assert B.main(["--db-url", url, "--map", map_path, "--org", org_id,
                   "--execute", "--ledger-dir", str(ledger_dir)]) == 0
    capsys.readouterr()
    assert B.main(["--db-url", url, "--map", map_path, "--org", org_id,
                   "--execute", "--ledger-dir", str(ledger_dir)]) == 0
    out = capsys.readouterr().out
    assert out.count("Database:") == 1
    assert "already on:" in out


def test_open_engine_refuses_master_sqlite_and_unconfirmed_production(monkeypatch):
    # Invented refs, set through the guard's settings.
    monkeypatch.setenv("DB_GUARD_SHARED_REF", "examplesharedrefabcd")
    monkeypatch.setenv("DB_GUARD_PRODUCTION_REF", "exampleproductionref")
    with pytest.raises(B.Refused, match="MASTER"):
        B.open_engine("postgresql://postgres.examplesharedrefabcd:pw@"
                      "aws-1-eu-west-1.pooler.supabase.com:6543/postgres",
                      production=False)
    with pytest.raises(B.Refused, match="PRODUCTION"):
        B.open_engine("postgresql://postgres.exampleproductionref:pw@"
                      "aws-1-eu-west-1.pooler.supabase.com:6543/postgres",
                      production=False)
    engine, label, _ = B.open_engine(
        "postgresql://postgres.exampleproductionref:pw@"
        "aws-1-eu-west-1.pooler.supabase.com:6543/postgres", production=True)
    engine.dispose()
    assert label.startswith("PRODUCTION")


def test_open_engine_sqlite_needs_the_test_flag(monkeypatch):
    monkeypatch.delenv(ALLOW, raising=False)
    with pytest.raises(B.Refused, match="tests only"):
        B.open_engine("sqlite:///:memory:", production=False)
    assert os.environ.get(ALLOW) != "1"


def test_ledger_dir_inside_the_repo_is_refused():
    with pytest.raises(B.Refused, match="git work tree"):
        B._refuse_inside_repo(Path(__file__).resolve().parent)


# --- the one-switch rule ------------------------------------------------------------


def test_no_module_under_app_assigns_typed_tags():
    """ONLY tools/backfill_clinic_tags.py --execute flips the switch: no module
    under app/ may assign it (read-only everywhere else)."""
    offenders = []
    root = Path(__file__).resolve().parent.parent / "app"
    for path in sorted(root.rglob("*.py")):
        tree = ast.parse(path.read_text(encoding="utf-8-sig"))
        for node in ast.walk(tree):
            if isinstance(node, ast.Attribute) and node.attr == "typed_tags":
                if isinstance(node.ctx, (ast.Store, ast.Del)):
                    offenders.append(str(path))
    assert offenders == []


# --- the docstring -----------------------------------------------------------------------------


def test_docstring_matches_the_documented_behavior():
    assert "kept as text only" in (B.__doc__ or "")
    assert "the tag itself is never rewritten" not in (B.__doc__ or "")
    assert "no row, no link" not in (B.__doc__ or "")

