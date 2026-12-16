"""The vocabulary reader (app/vocabulary.py).

Reads the committed app/vocabulary.json;
covers lookup, lookup_token, entry, suggest and the mtime+size loader.
"""
from __future__ import annotations

import json
import logging

import pytest

from app import vocabulary


ALL_KINDS = ("specialty", "subspecialty", "procedure", "condition", "test", "service")


def _all_spellings(data):
    out = set()
    for e in data["entries"]:
        out.add(e["canonical"])
        out.update(e["replaces"])
    return out


def _raw():
    return json.loads(vocabulary.DEFAULT_PATH.read_text(encoding="utf-8"))


# --- Spellings and joints ---------------------------------------

def test_gi_and_gastro_map_to_gastroenterology():
    assert vocabulary.lookup("specialty", "GI") == [
        ("specialty:gastroenterology", "Gastroenterology")]
    assert vocabulary.lookup("specialty", "Gastro") == [
        ("specialty:gastroenterology", "Gastroenterology")]
    assert vocabulary.lookup("specialty", "gastro ") == [
        ("specialty:gastroenterology", "Gastroenterology")]


def test_ortho_maps_to_orthopedics():
    assert vocabulary.lookup("specialty", "Ortho") == [
        ("specialty:orthopedics", "Orthopedics")]


def test_hematology_joints_split_in_order():
    assert vocabulary.lookup("specialty", "Hematology and Oncology") == [
        ("specialty:hematology", "Hematology"),
        ("specialty:oncology", "Oncology")]
    assert vocabulary.lookup("specialty", "Hematology/Oncology") == [
        ("specialty:hematology", "Hematology"),
        ("specialty:oncology", "Oncology")]
    # The halves still resolve on their own.
    assert vocabulary.lookup("specialty", "Hematology") == [
        ("specialty:hematology", "Hematology")]
    assert vocabulary.lookup("specialty", "Oncology") == [
        ("specialty:oncology", "Oncology")]


def test_therapy_joints_split_main_first():
    assert vocabulary.lookup("specialty", "OT/PT") == [
        ("specialty:occupational-therapy", "Occupational Therapy"),
        ("specialty:physical-therapy", "Physical Therapy")]
    assert vocabulary.lookup("specialty", "PT/OT") == [
        ("specialty:physical-therapy", "Physical Therapy"),
        ("specialty:occupational-therapy", "Occupational Therapy")]


def test_sleep_joints_split_in_order():
    for spelling in ("Pulmonology/Sleep Medicine", "Pulmolonogy/Sleep Medicine",
                     "Pulmonary and Sleep Medicine"):
        assert vocabulary.lookup("specialty", spelling) == [
            ("specialty:pulmonology", "Pulmonology"),
            ("specialty:sleep-medicine", "Sleep Medicine")], spelling


def test_hospice_palliative_never_splits():
    # Hospice/Palliative is a spelling of the
    # one specialty Hospice and Palliative Care, never split in two.
    assert vocabulary.lookup("specialty", "Hospice/Palliative") == [
        ("specialty:hospice-and-palliative-care", "Hospice and Palliative Care")]
    for kind in ALL_KINDS:
        if kind != "specialty":
            assert vocabulary.lookup(kind, "Hospice/Palliative") == []
    for kind in ALL_KINDS:
        assert vocabulary.lookup(kind, "Orthotics and Prosthetics") == []


def test_general_dentistry_is_a_service_under_dentistry():
    found = vocabulary.entry("service:general-dentistry")
    assert found is not None
    assert found.canonical == "General Dentistry"
    assert found.parents == ("specialty:dentistry",)
    assert vocabulary.lookup("specialty", "General Dentistry") == []
    assert vocabulary.lookup("service", "General Dentistry") == [
        ("service:general-dentistry", "General Dentistry")]


def test_allergy_immunotherapy_carries_look_alikes():
    found = vocabulary.entry("procedure:allergy-immunotherapy")
    assert found is not None
    assert set(found.look_alikes) >= {
        "specialty:allergy", "condition:seasonal-allergies"}


def test_eating_disorders_carries_its_note():
    found = vocabulary.entry("condition:eating-disorders")
    assert found is not None
    assert found.note == (
        "Name the specific eating disorder in the office’s notes, "
        "not as another condition.")


def test_no_note_carries_a_straight_apostrophe():
    # The typographic ’ (U+2019) is the form used; a straight '
    # means a spelling slipped past the typography.
    for found in vocabulary.load().entries:
        if found.note:
            assert "'" not in found.note, found.key


def test_psychiatry_psychology_under_behavioral_health():
    for name in ("Psychiatry", "Psychology"):
        hits = vocabulary.lookup("subspecialty", name)
        assert len(hits) == 1
        found = vocabulary.entry(hits[0][0])
        assert found is not None
        assert found.kind == "subspecialty"
        assert found.parents == ("specialty:behavioral-health",)


def test_cardio_pair_maps_to_cardiology():
    assert vocabulary.lookup("specialty", "Cardiovascular Disease") == [
        ("specialty:cardiology", "Cardiology")]
    assert vocabulary.lookup("specialty", "Cardiovascular Medicine") == [
        ("specialty:cardiology", "Cardiology")]


def test_close_calls_are_not_mapped():
    data = _raw()
    by_printed = {c["printed"]: c for c in data["close_calls"]}
    assert by_printed["Cardiology and Heart Health"]["why"] == "undecided"
    assert by_printed["Cardiothoracic Surgery"]["why"] == "undecided"
    spellings = _all_spellings(data)
    assert "Cardiology and Heart Health" not in spellings
    assert "Cardiothoracic Surgery" not in spellings


# --- Lookup rules ------------------------------------------------------------

def test_every_replaces_spelling_maps_to_its_own_entry():
    data = _raw()
    by_key = {e["key"]: e for e in data["entries"]}
    for e in data["entries"]:
        if e["rule"] == "search_only":
            continue
        for spelling in e["replaces"]:
            hits = vocabulary.lookup(e["kind"], spelling)
            assert hits, (e["key"], spelling)
            if e["rule"] == "joint":
                assert [h[0] for h in hits] == list(e["stands_for"])
            else:
                assert hits == [(e["key"], e["canonical"])]


def test_no_not_same_name_maps_to_its_near_entry():
    import json
    from pathlib import Path
    data = _raw()
    by_canonical = {}
    for e in data["entries"]:
        by_canonical.setdefault(e["canonical"].lower(), []).append(e)
    base_path = (Path(vocabulary.DEFAULT_PATH).parent
                 / "vocabulary_sources" / "specialty_aliases.base.json")
    base = json.loads(base_path.read_text(encoding="utf-8"))
    for row in base["not_same"]:
        for near_entry in by_canonical.get(row["near"].lower(), []):
            hits = vocabulary.lookup(near_entry["kind"], row["name"])
            assert all(h[0] != near_entry["key"] for h in hits), row


def test_canonical_maps_to_itself():
    data = _raw()
    for e in data["entries"]:
        if e["rule"] == "search_only" or e["reserved"]:
            continue
        hits = vocabulary.lookup(e["kind"], e["canonical"])
        assert hits, e["key"]
        if e["rule"] == "joint":
            assert [h[0] for h in hits] == list(e["stands_for"])
        else:
            assert hits[0] == (e["key"], e["canonical"])


def test_search_only_returns_nothing():
    # Physiotherapy left the search-only names; Otolaryngology-Head and
    # Neck Surgery, another, took its place here.
    for spelling in ("Otolaryngology-Head and Neck Surgery", "Allergy and Immunology"):
        for kind in ALL_KINDS:
            assert vocabulary.lookup(kind, spelling) == [], (kind, spelling)


def test_lookup_rejects_bad_kind():
    with pytest.raises(ValueError):
        vocabulary.lookup("clinic", "GI")
    with pytest.raises(ValueError):
        vocabulary.suggest("clinic", "gi")


def test_lookup_blank_and_unknown():
    assert vocabulary.lookup("specialty", "   ") == []
    assert vocabulary.lookup("specialty", "No Such Specialty Xyz") == []


def test_clinic_marks_absent():
    data = _raw()
    assert "IMT" not in _all_spellings(data)
    assert "THAT" not in _all_spellings(data)
    for kind in ALL_KINDS:
        assert vocabulary.lookup(kind, "IMT") == []
        assert vocabulary.lookup(kind, "THAT") == []


def test_heart_disease_in_women_absent():
    data = _raw()
    assert "Heart Disease in Women" not in _all_spellings(data)


def test_empty_replaces_canonical_still_indexed():
    hits = vocabulary.lookup("subspecialty", "Consultative Cardiology")
    assert hits == [("subspecialty:consultative-cardiology",
                     "Consultative Cardiology")]


def test_lookup_token_returns_the_procedure():
    # Colonoscopy is not a vocabulary entry; Vasectomy is a real
    # procedure entry, so the token rule is pinned on it instead.
    hits = vocabulary.lookup_token("Vasectomy")
    assert [h.key for h in hits] == ["procedure:vasectomy"]
    hits = vocabulary.lookup_token("Botox Injections")
    assert [h.key for h in hits] == ["procedure:botulinum-toxin-injections"]


def test_lookup_token_subspecialty_wins_first(tmp_path):
    import shutil
    # 'Sleep' is a subspecialty spelling; the token walk takes the first
    # kind with a hit.
    hits = vocabulary.lookup_token("Sleep")
    assert [h.key for h in hits] == ["subspecialty:sleep-medicine"]


def test_lookup_token_ambiguous_across_kinds_returns_empty(tmp_path):
    import shutil
    path = tmp_path / "vocabulary.json"
    shutil.copyfile(vocabulary.DEFAULT_PATH, path)
    data = json.loads(path.read_text(encoding="utf-8"))
    for e in data["entries"]:
        if e["key"] == "condition:erectile-dysfunction":
            e["replaces"] = sorted(set(e["replaces"]) | {"Vasectomy"})
    path.write_text(json.dumps(data, indent=2, sort_keys=True) + "\n",
                    encoding="utf-8")
    vocabulary.reset_cache_for_tests()
    try:
        vocab = vocabulary.load(path)
        assert [h.key for h in vocab.lookup_token("Vasectomy")] == []
    finally:
        vocabulary.reset_cache_for_tests()


def test_suggest_never_reserved_or_clinic_marks():
    for kind in ALL_KINDS:
        for got, _matched in vocabulary.suggest(kind, "a", limit=20):
            assert not got.reserved, got.key
            assert got.canonical not in ("IMT", "THAT")


def test_suggest_prefix_before_substring():
    got = vocabulary.suggest("specialty", "gastro", limit=5)
    assert got
    first, matched = got[0]
    assert first.key == "specialty:gastroenterology"
    assert matched == "Gastroenterology"


def test_entry_unknown_key_returns_none():
    assert vocabulary.entry("specialty:no-such-thing") is None


def test_every_undecided_close_call_maps_to_nothing():
    data = _raw()
    undecided = [c for c in data["close_calls"] if c["why"] == "undecided"]
    assert undecided
    for c in undecided:
        for kind in ALL_KINDS:
            assert vocabulary.lookup(kind, c["printed"]) == [], (kind, c)


def test_not_same_are_plain_strings_and_entries_hashable():
    data = _raw()
    for e in data["entries"]:
        assert all(isinstance(n, str) for n in e["not_same"]), e["key"]
    vocab = vocabulary.load()
    for e in vocab.entries:
        assert isinstance(e.not_same, tuple)
        hash(e)  # every entry stays hashable (frozen dataclass)
    proc = vocab.entry("procedure:allergy-immunotherapy")
    assert proc is not None
    assert "Allergy" in proc.not_same
    service = vocab.entry("service:allergy")
    assert service is not None
    assert "Allergy Immunotherapy" in service.not_same


# --- Loader ------------------------------------------------------------------

def test_loader_caches_and_reloads_on_change(tmp_path):
    import shutil
    path = tmp_path / "vocabulary.json"
    shutil.copyfile(vocabulary.DEFAULT_PATH, path)
    vocabulary.reset_cache_for_tests()
    first = vocabulary.load(path)
    second = vocabulary.load(path)
    assert first is second
    data = json.loads(path.read_text(encoding="utf-8"))
    data["entries"] = [e for e in data["entries"]
                       if e["key"] != "service:general-dentistry"]
    path.write_text(json.dumps(data, indent=2, sort_keys=True) + "\n",
                    encoding="utf-8")
    third = vocabulary.load(path)
    assert third is not first
    assert third.entry("service:general-dentistry") is None
    vocabulary.reset_cache_for_tests()


def test_bad_file_at_new_path_returns_empty_not_last_good(tmp_path):
    import shutil
    first_path = tmp_path / "first.json"
    shutil.copyfile(vocabulary.DEFAULT_PATH, first_path)
    vocabulary.reset_cache_for_tests()
    try:
        good = vocabulary.load(first_path)
        assert good.entries
        bad_path = tmp_path / "bad.json"
        bad_path.write_text("{not json", encoding="utf-8")
        empty = vocabulary.load(bad_path)
        assert empty is not good
        assert empty.entries == ()
    finally:
        vocabulary.reset_cache_for_tests()


def test_bad_file_logs_once_and_keeps_last_good(tmp_path, caplog):
    import shutil
    path = tmp_path / "vocabulary.json"
    shutil.copyfile(vocabulary.DEFAULT_PATH, path)
    vocabulary.reset_cache_for_tests()
    good = vocabulary.load(path)
    assert good.entries
    path.write_text("{not json", encoding="utf-8")
    with caplog.at_level(logging.WARNING, logger="app.vocabulary"):
        kept = vocabulary.load(path)
        again = vocabulary.load(path)
    assert kept is good
    assert again is good
    warnings = [r for r in caplog.records if "failed to load" in r.message]
    assert len(warnings) == 1
    vocabulary.reset_cache_for_tests()


# --- exact keys ------------------------------------------


def test_exact_key_names_the_typed_entry():
    vocab = vocabulary.load()
    assert vocab.exact_key("specialty", "OBGYN") == "specialty:obstetrics-and-gynecology"
    assert vocab.exact_key("specialty", "obgyn ") == "specialty:obstetrics-and-gynecology"
    # Joints count: the index hit, before stands_for expansion.
    assert vocab.exact_key("specialty", "PT/OT") == "joint:pt-ot"
    assert vocab.exact_key("specialty", "No Such Thing Xyz") is None
    assert vocab.exact_key("test", "Echocardiography") == "test:echocardiography"
    # "Echo" is only an abbreviation in the file: it names nothing exactly.
    assert vocab.exact_key("test", "Echo") is None


def test_exact_token_key_follows_lookup_token():
    vocab = vocabulary.load()
    assert vocab.exact_token_key("Echocardiography") == "test:echocardiography"
    assert vocab.exact_token_key("Echo") is None
    assert vocab.exact_token_key("No Such Thing Xyz") is None


def test_exact_token_key_none_when_ambiguous(tmp_path):
    import shutil
    path = tmp_path / "vocabulary.json"
    shutil.copyfile(vocabulary.DEFAULT_PATH, path)
    data = json.loads(path.read_text(encoding="utf-8"))
    for e in data["entries"]:
        if e["key"] == "condition:erectile-dysfunction":
            e["replaces"] = sorted(set(e["replaces"]) | {"Vasectomy"})
    path.write_text(json.dumps(data, indent=2, sort_keys=True) + "\n",
                    encoding="utf-8")
    vocabulary.reset_cache_for_tests()
    try:
        vocab = vocabulary.load(path)
        assert vocab.exact_token_key("Vasectomy") is None
    finally:
        vocabulary.reset_cache_for_tests()


def test_neurology_neurotology_carry_the_note():
    note = ("Neurology is the specialty for the brain and nerves. "
            "Neurotology is a subspecialty of ear doctors, for complex "
            "hearing and balance problems.")
    neuro = vocabulary.entry("specialty:neurology")
    assert neuro is not None
    assert neuro.note == note
    assert set(neuro.look_alikes) == {"subspecialty:neurotology"}
    oto = vocabulary.entry("subspecialty:neurotology")
    assert oto is not None
    assert oto.note == note
    assert set(oto.look_alikes) == {"specialty:neurology"}
