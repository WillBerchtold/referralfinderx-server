"""A held clinic searches exactly as before the alias list was regenerated.

The regenerated `app/specialty_aliases.json` moved the narrow name set:
`Hematology/Oncology` stopped standing for "Hematology and Oncology" (now a
joint name of Hematology + Oncology), and GI/Gastro/Ortho entries widened
other names. `names_for(..., widen=False)` -- the set every held-clinic
search, option count and reason reads -- must therefore read the frozen
list (`app/specialty_aliases_held.json`), while `widen=True` keeps the new
list.
"""
from __future__ import annotations

import json
import re

from ._specialty_links import turn_on_specialty_links


def _base_normalise(name: str) -> str:
    return re.sub(r"\s+", " ", (name or "").strip()).lower()


def _base_names_for(specialty: str, frozen_data: dict) -> set:
    """The whole narrow algorithm -- `specialty` plus every reviewed-list name
    standing for it -- run over the frozen file's data, so the expected sets
    below come from the frozen bytes, never from hand-written literals."""
    if not specialty:
        return set()
    target = _base_normalise(specialty)
    names = {specialty}
    for entry in frozen_data["entries"]:
        if target in {_base_normalise(s) for s in entry["stands_for"]}:
            names.add(entry["name"])
    return names


def _frozen_data() -> dict:
    from app import specialty_aliases

    return json.loads(specialty_aliases.HELD_DEFAULT_PATH.read_text(encoding="utf-8"))


def _vocabulary_canonicals() -> list:
    from pathlib import Path

    vocab = json.loads((Path(__file__).resolve().parent.parent / "app" / "vocabulary.json")
                       .read_text(encoding="utf-8"))
    return [e["canonical"] for e in vocab["entries"]]


def test_narrow_names_match_base_for_every_alias_and_vocabulary_name():
    """For every name the frozen file knows (each entry's name and each
    `stands_for`) and every canonical in `app/vocabulary.json`,
    `names_for(name)` (narrow) equals the frozen-list result."""
    from app import specialty_aliases
    from app.directory_search import names_for

    specialty_aliases.reset_cache_for_tests()
    frozen = _frozen_data()
    names = set()
    for entry in frozen["entries"]:
        names.add(entry["name"])
        names.update(entry["stands_for"])
    # The live-only names too (GI, Gastro, Ortho, ...): the narrow read must
    # ignore the live list for every name, not just the frozen ones.
    for entry in specialty_aliases.load().entries:
        names.add(entry.name)
        names.update(entry.stands_for)
    names.update(_vocabulary_canonicals())
    assert len(names) > 200
    mismatched = {
        n for n in names if names_for(n) != _base_names_for(n, frozen)
    }
    assert mismatched == set(), sorted(mismatched)[:10]


def test_held_search_finds_slash_offices_and_counts_them_like_base(db_session):
    """A held clinic searching "Hematology and Oncology" finds offices whose
    text is "Hematology/Oncology" (a common slash spelling), and its option
    count for the joint name matches the base count; the same fixture on a
    clinic with specialty links on finds them through the widened names."""
    from app import specialty_aliases, specialty_links
    from app.directory_search import names_for, normalise, specialty_predicates
    from app.models import Office, Organization, Specialty
    from app.routers.specialties import _specialty_option_counts

    specialty_aliases.reset_cache_for_tests()
    frozen = _frozen_data()
    assert names_for("Hematology and Oncology") == _base_names_for("Hematology and Oncology", frozen)
    assert names_for("Hematology and Oncology") == {"Hematology and Oncology", "Hematology/Oncology"}

    db = db_session
    held = Organization(name="Fixture Held HemOnc Clinic", slug="fixture-held-hemonc")
    db.add(held)
    db.flush()
    linked = Organization(name="Fixture Linked HemOnc", slug="fixture-linked-hemonc", specialty_links=False)
    turn_on_specialty_links(linked)
    db.add(linked)
    db.flush()
    assert specialty_links.release1_search_applies(db, held.id) is False
    assert specialty_links.release1_search_applies(db, linked.id) is True
    for org in (held, linked):
        joint = Specialty(org_id=org.id, name="Hematology and Oncology")
        db.add(joint)
        db.flush()
        db.add(Office(org_id=org.id, provider_name=f"Fixture {org.slug} HemOnc Office",
                      specialty="Hematology/Oncology", location="Fixture Town"))
    db.commit()

    for org, widened in ((held, False), (linked, True)):
        widen = specialty_links.release1_search_applies(db, org.id)
        assert widen is widened
        preds = specialty_predicates(org.id, "Hematology and Oncology", widen=widen)
        found = db.query(Office).filter(
            Office.org_id == org.id,
            Office.specialty == "Hematology/Oncology",
            preds.any_match).count()
        assert found == 1, org.slug
        counts = {r["value"]: r["count"] for r in _specialty_option_counts(db, org.id)}
        assert counts["Hematology and Oncology"] == 1, org.slug
    # The held count is the base count: the frozen narrow names credit the
    # slash-text office under the joint-name option.
    base_names = {normalise(n) for n in _base_names_for("Hematology and Oncology", frozen)}
    assert normalise("Hematology/Oncology") in base_names

    # Widening proof: an "Oncology" office is found by the joint-name search
    # only where specialty links apply (found == 1 alone would also pass on the
    # frozen narrow set).
    for org in (held, linked):
        db.add(Office(org_id=org.id, provider_name=f"Fixture {org.slug} Oncology Office",
                      specialty="Oncology", location="Fixture Town"))
    db.commit()
    for org, expect in ((held, 0), (linked, 1)):
        widen = specialty_links.release1_search_applies(db, org.id)
        preds = specialty_predicates(org.id, "Hematology and Oncology", widen=widen)
        found = db.query(Office).filter(
            Office.org_id == org.id,
            Office.specialty == "Oncology",
            preds.any_match).count()
        assert found == expect, org.slug
    db.rollback()


def test_held_file_is_pinned_to_the_base_bytes():
    """The frozen file is byte-identical to the reviewed base vocabulary: an
    edit to it fails here, not silently."""
    import hashlib
    from pathlib import Path

    from app import specialty_aliases

    raw = specialty_aliases.HELD_DEFAULT_PATH.read_bytes()
    assert hashlib.sha256(raw).hexdigest() == (
        "0e783ea8a44456d75614e9c4a7acc6fa1cb06e14159cbae6ca311f608531312c"
    )
    base = (Path(__file__).resolve().parent.parent / "app" / "vocabulary_sources"
            / "specialty_aliases.base.json")
    assert raw == base.read_bytes()


