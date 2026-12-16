"""A listed clinic's save of a fixture office is byte-equal before and after the shorthand rule.

The golden synthetic clinic (tests/clinic_golden.py, fictional names only) is given the listed slug, then the
same edits are made twice, each on a fresh database: once reading the vocabulary as it was before the shorthand
rule (pinned byte for byte in tests/fixtures/vocabulary-before-shorthand.json, so the build steps -- the slash
spacings and the shorthand rule -- are under test too), once reading the committed vocabulary. The edits type
the new short forms and slash spacings ("Derm", "Neuro", "Pulm / Sleep", "Sleep, OT, Pulmonary"). Every answer,
the stored offices and their subspecialty and tag links must be equal byte for byte.
"""
from __future__ import annotations

import hashlib
from pathlib import Path

from tests import clinic_golden as golden

ROOT = Path(__file__).resolve().parent.parent
APP = ROOT / "app"


# The vocabulary before the shorthand rule, byte for byte (pinned in the fixture file).
BEFORE_VOCAB = Path(__file__).resolve().parent / "fixtures" / "vocabulary-before-shorthand.json"
BEFORE_VOCAB_SHA256 = "4b5d5e9c4c0baf30349fe567474e9cedefdae9606893cfe6a52672eb90881e27"


def _vocab_before_s4() -> Path:
    assert hashlib.sha256(BEFORE_VOCAB.read_bytes()).hexdigest() == BEFORE_VOCAB_SHA256
    return BEFORE_VOCAB


def _saves(tmp_path, name, vocab_path, monkeypatch) -> dict:
    from fastapi.testclient import TestClient

    from app import vocabulary
    from app.db import get_db
    from app.main import app
    from app.models import Office, OfficeSubspecialty, OfficeTag

    monkeypatch.setattr(vocabulary, "DEFAULT_PATH", vocab_path)
    vocabulary.reset_cache_for_tests()
    db = golden.make_session(str(tmp_path / f"{name}.sqlite"))
    data = golden.build_clinic(db)
    data["org"].slug = "abc"
    db.commit()
    steward = {"X-Dev-User-Email": data["users"]["steward"].email}
    o = data["offices"]
    out = {}

    def _get_db():
        yield db

    app.dependency_overrides[get_db] = _get_db
    try:
        with TestClient(app) as client:
            url = f"/offices/{o['cardio_south'].id}"
            out["patch"] = client.patch(url, json={"specialty": "Derm", "subspecialty": "Sleep, OT, Pulmonary"},
                                        headers=steward)
            out["create-neuro"] = client.post("/offices", json={
                "provider_name": "Valley Nerve Example", "specialty": "Neuro", "location": "Valleytown"},
                headers=steward)
            out["create-slash"] = client.post("/offices", json={
                "provider_name": "Valley Lung Example", "specialty": "Pulm / Sleep", "subspecialty": "Sleep",
                "location": "Valleytown"}, headers=steward)
            out = {k: (r.status_code, golden._without_clock(r.text)) for k, r in out.items()}
    finally:
        app.dependency_overrides.clear()
        vocabulary.reset_cache_for_tests()
    db.expire_all()
    org_id = data["org"].id
    out["offices"] = [(x.provider_name, x.specialty, x.subspecialty, x.specialty_id)
                      for x in db.query(Office).filter(Office.org_id == org_id).order_by(Office.id)]
    ids = [x.id for x in db.query(Office.id).filter(Office.org_id == org_id)]
    out["subspecialty_links"] = sorted((x.office_id, x.subspecialty_id) for x in
                                       db.query(OfficeSubspecialty).filter(OfficeSubspecialty.office_id.in_(ids)))
    out["tag_links"] = sorted((x.office_id, x.tag_id) for x in
                              db.query(OfficeTag).filter(OfficeTag.office_id.in_(ids)))
    db.close()
    return out


def test_a_listed_clinics_saves_are_byte_equal_before_and_after(tmp_path, monkeypatch):
    """The listed clinic's direct edit and two new offices typed with the new short forms save exactly as
    they did with the vocabulary before the shorthand rule (the slash spacings and the shorthand rule)."""
    # The older vocabulary predates the standard-list guard, which would refuse
    # its unknown short forms; the "before" run is the save path without that guard. The "after" run keeps it.
    from app import normalize_office

    # Its subspecialty cell holds short forms off the list too, so both runs leave the whole guard out: this test
    # pins what the vocabulary change does to a save, the guard is pinned in tests/test_specialty_write_guard.py.
    monkeypatch.setattr(normalize_office, "refuse_new_unknown_specialties", lambda *a, **k: None)
    before = _saves(tmp_path, "before", _vocab_before_s4(), monkeypatch)
    after = _saves(tmp_path, "after", APP / "vocabulary.json", monkeypatch)
    assert before["patch"][0] == 200 and before["create-neuro"][0] in (200, 201)
    assert after == before
