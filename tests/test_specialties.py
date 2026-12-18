import pytest

from app.models import (
    DirectoryGroup,
    Office,
    OfficeSubspecialty,
    Practice,
    Provider,
    Specialty,
    Subspecialty,
    Tag,
)

from .conftest import auth_headers

STEWARD = auth_headers("steward@example.org")


def test_staff_can_list_but_not_rename_specialty(client, seeded):
    resp = client.get("/specialties", headers=auth_headers("staff@example.org"))
    assert resp.status_code == 200
    assert {row["value"]: row["count"] for row in resp.json()} == {"Cardiology": 2}

    resp = client.patch(
        "/specialties/rename", json={"old_value": "Cardiology", "new_value": "Cardio"},
        headers=auth_headers("staff@example.org"),
    )
    assert resp.status_code == 403


def test_steward_rename_specialty_propagates_to_all_offices(client, seeded):
    resp = client.patch(
        # "Cardiovascular Medicine" spells the Cardiology entry, so a rename
        # to it writes the standard spelling; the propagation is shown with another standard name.
        "/specialties/rename", json={"old_value": "Cardiology", "new_value": "Nephrology"},
        headers=auth_headers("steward@example.org"),
    )
    assert resp.status_code == 200
    assert resp.json()["affected"] == 2

    office_id = seeded["offices"]["cardio_pdvc"].id
    office = client.get(f"/offices/{office_id}", headers=auth_headers("staff@example.org")).json()
    assert office["specialty"] == "Nephrology"


def test_delete_specialty_clears_or_reassigns(client, seeded):
    resp = client.delete(
        # A survivor new to the catalog is a standard name.
        "/specialties/Cardiology", params={"replacement": "Gastroenterology"},
        headers=auth_headers("steward@example.org"),
    )
    assert resp.status_code == 200
    assert resp.json()["affected"] == 2


def test_affected_offices_preview(client, seeded):
    resp = client.get("/specialties/Cardiology/affected", headers=auth_headers("steward@example.org"))
    assert resp.status_code == 200
    assert resp.json()["count"] == 2


def test_subspecialty_rename_touches_only_the_matching_token(client, seeded, db_session):
    office = seeded["offices"]["cardio_pdvc"]
    office.subspecialty = "Pediatric, THAT, Lipid Clinic"
    db_session.commit()

    resp = client.patch(
        "/subspecialties/rename", json={"old_value": "THAT", "new_value": "Interventional Cardiology"},
        headers=auth_headers("steward@example.org"),
    )
    assert resp.status_code == 200
    assert resp.json()["affected"] == 1

    updated = client.get(f"/offices/{office.id}", headers=auth_headers("staff@example.org")).json()
    tokens = {t.strip() for t in updated["subspecialty"].split(",")}
    assert tokens == {"Pediatric", "Interventional Cardiology", "Lipid Clinic"}


def test_subspecialty_delete_removes_only_that_token(client, seeded, db_session):
    office = seeded["offices"]["cardio_pdvc"]
    office.subspecialty = "Pediatric, THAT"
    db_session.commit()

    resp = client.delete("/subspecialties/THAT", headers=auth_headers("steward@example.org"))
    assert resp.status_code == 200

    updated = client.get(f"/offices/{office.id}", headers=auth_headers("staff@example.org")).json()
    assert updated["subspecialty"].strip() == "Pediatric"


def test_merge_specialties(client, seeded, db_session):
    o2 = seeded["offices"]["cardio_cranston"]
    o2.specialty = "Cardio"
    db_session.commit()

    resp = client.post(
        "/specialties/merge", json={"source_values": ["Cardiology", "Cardio"], "target_value": "Cardiology"},
        headers=auth_headers("steward@example.org"),
    )
    assert resp.status_code == 200
    assert resp.json()["affected"] == 2

    resp = client.get("/specialties", headers=auth_headers("staff@example.org"))
    assert {row["value"]: row["count"] for row in resp.json()} == {"Cardiology": 2}


def test_quality_report_flags_near_duplicates_and_unmapped_locations(client, seeded, db_session):
    o2 = seeded["offices"]["cardio_cranston"]
    o2.specialty = "Cardiologyy"  # near-duplicate typo of "Cardiology"
    o2.location = "Nowhereville"  # not in location_mappings
    db_session.commit()

    resp = client.get("/quality-report", headers=auth_headers("steward@example.org"))
    assert resp.status_code == 200
    body = resp.json()
    assert any({"Cardiology", "Cardiologyy"} == {p[0], p[1]} for p in body["near_duplicate_specialties"])
    assert any(u["location"] == "Nowhereville" for u in body["unmapped_locations"])


def _near_duplicates_unbounded(values, cutoff=0.86):
    """The reference implementation: every pair, full ratio, sorted by ratio."""
    import difflib
    pairs = []
    for i, a in enumerate(values):
        for b in values[i + 1:]:
            ratio = difflib.SequenceMatcher(None, a.lower(), b.lower()).ratio()
            if ratio >= cutoff:
                pairs.append([a, b, round(ratio, 3)])
    return sorted(pairs, key=lambda p: -p[2])


def test_near_duplicates_matches_the_unbounded_list_below_the_cap():
    # The cheap pre-checks and the reused
    # matcher change no pair and no order while the list fits under the cap.
    import random

    from app.routers.specialties import _near_duplicates
    rng = random.Random(7)
    words = ["Cardiology", "Cardiologyy", "Cardio logy", "Dermatology", "Dermatolgy",
             "Neurology", "Neurolgy", "Pediatrics", "Pediatric", "Oncology", "Onkology",
             "Physical Therapy", "Physical Therapy ", "OB/GYN", "OBGYN", "ENT", "E.N.T."]
    values = sorted(set(words + ["".join(rng.choice("abcde") for _ in range(8)) for _ in range(40)]))
    expected = _near_duplicates_unbounded(values)
    assert len(expected) < 200
    assert _near_duplicates(values) == expected


def test_near_duplicates_is_capped_at_the_closest_pairs():
    # 400 near-identical values made 79,800 qualifying pairs and a 63 MB
    # /quality-report on a synthetic clinic. The report keeps the
    # closest NEAR_DUPLICATE_LIMIT pairs -- the unbounded list's own head.
    from app.routers.specialties import NEAR_DUPLICATE_LIMIT, _near_duplicates
    values = sorted(f"synthetic-offices-specialty-{i}" for i in range(400))
    capped = _near_duplicates(values)
    assert len(capped) == NEAR_DUPLICATE_LIMIT == 200
    assert capped == _near_duplicates_unbounded(values)[:NEAR_DUPLICATE_LIMIT]


def test_near_duplicates_stops_at_its_pair_budget_and_says_so():
    # 900 near-identical values took ~10 s per list; the work
    # stops after NEAR_DUPLICATE_MAX_PAIRS comparisons and reports truncation.
    # 300 values (44,850 pairs) is under the budget: a real clinic never hits it.
    from app.routers.specialties import NEAR_DUPLICATE_MAX_PAIRS, _near_duplicates
    assert NEAR_DUPLICATE_MAX_PAIRS == 100_000
    small, big = {}, {}
    _near_duplicates([f"value-{i}" for i in range(300)], stats=small)
    assert small == {"pairs_examined": 44_850, "truncated": False}
    _near_duplicates(sorted(f"synthetic-offices-specialty-{i}" for i in range(900)), stats=big)
    assert big == {"pairs_examined": NEAR_DUPLICATE_MAX_PAIRS, "truncated": True}


def test_quality_report_says_when_near_duplicates_were_cut_short(client, seeded, db_session):
    body = client.get("/quality-report", headers=auth_headers("steward@example.org")).json()
    assert body["near_duplicates_truncated"] is False


def test_quality_report_near_duplicate_lists_are_bounded(client, seeded, db_session):
    org_id = seeded["offices"]["cardio_cranston"].org_id
    for i in range(300):
        db_session.add(Office(org_id=org_id, provider_name=f"Bulk {i}",
                              specialty=f"Cardiology variant {i:03d}",
                              subspecialty=f"Heart failure variant {i:03d}"))
    db_session.commit()

    resp = client.get("/quality-report", headers=auth_headers("steward@example.org"))
    assert resp.status_code == 200
    body = resp.json()
    assert len(body["near_duplicate_specialties"]) == 200
    assert len(body["near_duplicate_subspecialties"]) <= 200
    ratios = [p[2] for p in body["near_duplicate_specialties"]]
    assert ratios == sorted(ratios, reverse=True)


# ─── Catalog rows other rows point at ────────────────────────────────────────
#
# A delete rewrites the offices' text and then deletes a catalog row; a row their
# specialty_id still names would be refused by the database (offices_specialty_id_fkey).
# Practices, providers and tags point at the catalog too. Every link moves
# to the surviving row or is cleared, in the same transaction as the delete.

@pytest.fixture()
def catalog_in_use(db_session, seeded):
    """Cardiology and Cardio in the catalog, Cardiology named by an office, a
    practice, a provider and a subspecialty's parent; Echo and Echocardiography
    likewise, Echo named by a tag and by two offices, one of which carries
    Echocardiography as well."""
    org = seeded["org"].id
    first, second = seeded["offices"]["cardio_pdvc"], seeded["offices"]["cardio_cranston"]
    cardiology = Specialty(org_id=org, name="Cardiology")
    cardio = Specialty(org_id=org, name="Cardio")
    group = DirectoryGroup(org_id=org, name="Downtown Health")
    db_session.add_all([cardiology, cardio, group])
    db_session.flush()
    echo = Subspecialty(org_id=org, name="Echo", specialty_id=cardiology.id)
    echocardiography = Subspecialty(org_id=org, name="Echocardiography", specialty_id=cardio.id)
    practice = Practice(org_id=org, group_id=group.id, specialty_id=cardiology.id, name="Dunholt Cardiology")
    provider = Provider(org_id=org, full_name="Jane Doe", specialty_id=cardiology.id)
    db_session.add_all([echo, echocardiography, practice, provider])
    db_session.flush()
    tag = Tag(org_id=org, tag_type="subspecialty", name="Echo", subspecialty_id=echo.id)
    first.specialty_id = cardiology.id
    first.subspecialty = "Echo, Echocardiography"
    second.subspecialty = "Echo"
    db_session.add_all([
        tag,
        OfficeSubspecialty(office_id=first.id, subspecialty_id=echo.id),
        OfficeSubspecialty(office_id=first.id, subspecialty_id=echocardiography.id),
        OfficeSubspecialty(office_id=second.id, subspecialty_id=echo.id),
    ])
    db_session.commit()
    return {"cardiology": cardiology.id, "cardio": cardio.id, "echo": echo.id,
            "echocardiography": echocardiography.id, "first": first.id, "second": second.id,
            "practice": practice.id, "provider": provider.id, "tag": tag.id}


def _catalog(db_session, model):
    db_session.expire_all()
    return {row.name for row in db_session.query(model)}


def _specialty_links(db_session, ids):
    """Office, practice, provider and Echo's parent: where each points now."""
    db_session.expire_all()
    return (db_session.get(Office, ids["first"]).specialty_id,
            db_session.get(Practice, ids["practice"]).specialty_id,
            db_session.get(Provider, ids["provider"]).specialty_id,
            db_session.get(Subspecialty, ids["echo"]).specialty_id)


def _subspecialty_links(db_session, ids):
    """The tag's subspecialty, and every office link as (office, subspecialty)."""
    db_session.expire_all()
    links = {(link.office_id, link.subspecialty_id) for link in db_session.query(OfficeSubspecialty)}
    return db_session.get(Tag, ids["tag"]).subspecialty_id, links


def test_deleting_a_specialty_in_use_with_no_replacement_is_refused(client, db_session, catalog_in_use):
    """A plain delete refuses with 409 when
    a practice or provider still points at the row as its main specialty --
    their offices could no longer be found. Nothing is written."""
    ids = catalog_in_use
    resp = client.delete("/specialties/Cardiology", headers=STEWARD)
    assert resp.status_code == 409
    assert "Cardiology" in resp.json()["detail"]
    assert _catalog(db_session, Specialty) == {"Cardiology", "Cardio"}
    assert _specialty_links(db_session, ids) == (ids["cardiology"],) * 4


def test_deleting_a_specialty_nothing_points_at_still_clears_office_text(client, db_session, seeded):
    """No practice or provider is copied from the master onto this specialty,
    so a plain delete with no replacement still succeeds."""
    resp = client.delete("/specialties/Cardiology", headers=STEWARD)
    assert resp.status_code == 200
    assert resp.json()["affected"] == 2
    assert _catalog(db_session, Specialty) == set()


def test_deleting_a_specialty_with_a_replacement_moves_its_links_there(client, db_session, catalog_in_use):
    ids = catalog_in_use
    resp = client.delete("/specialties/Cardiology", params={"replacement": "Cardio"}, headers=STEWARD)
    assert resp.status_code == 200
    assert _catalog(db_session, Specialty) == {"Cardio"}
    assert _specialty_links(db_session, ids) == (ids["cardio"],) * 4


def test_renaming_a_specialty_onto_an_existing_one_moves_every_link(client, db_session, catalog_in_use):
    ids = catalog_in_use
    resp = client.patch("/specialties/rename", json={"old_value": "Cardiology", "new_value": "Cardio"},
                        headers=STEWARD)
    assert resp.status_code == 200
    assert _catalog(db_session, Specialty) == {"Cardio"}
    assert _specialty_links(db_session, ids) == (ids["cardio"],) * 4


def test_merging_specialties_moves_every_link_to_the_target(client, db_session, catalog_in_use):
    """The target may be named among the sources, as the merge dialog sends it:
    its catalog row survives, and every link lands on it."""
    ids = catalog_in_use
    resp = client.post("/specialties/merge", json={"source_values": ["Cardiology", "Cardio"],
                                                   "target_value": "Cardio"}, headers=STEWARD)
    assert resp.status_code == 200
    assert resp.json()["affected"] == 2
    assert _catalog(db_session, Specialty) == {"Cardio"}
    assert _specialty_links(db_session, ids) == (ids["cardio"],) * 4


def test_deleting_a_subspecialty_in_use_clears_its_tag_and_office_links(client, db_session, catalog_in_use):
    ids = catalog_in_use
    resp = client.delete("/subspecialties/Echo", headers=STEWARD)
    assert resp.status_code == 200
    assert _catalog(db_session, Subspecialty) == {"Echocardiography"}
    tag, links = _subspecialty_links(db_session, ids)
    assert tag is None
    assert links == {(ids["first"], ids["echocardiography"])}


def test_merging_a_subspecialty_moves_its_tag_and_office_links(client, db_session, catalog_in_use):
    """The office that already carries the target keeps one link to it, not two."""
    ids = catalog_in_use
    resp = client.post("/subspecialties/merge", json={"source_values": ["Echo"],
                                                      "target_value": "Echocardiography"}, headers=STEWARD)
    assert resp.status_code == 200
    assert resp.json()["affected"] == 2
    assert _catalog(db_session, Subspecialty) == {"Echocardiography"}
    tag, links = _subspecialty_links(db_session, ids)
    assert tag == ids["echocardiography"]
    assert links == {(ids["first"], ids["echocardiography"]), (ids["second"], ids["echocardiography"])}


def test_renaming_a_subspecialty_onto_an_existing_one_moves_its_links(client, db_session, catalog_in_use):
    ids = catalog_in_use
    resp = client.patch("/subspecialties/rename", json={"old_value": "Echo", "new_value": "Echocardiography"},
                        headers=STEWARD)
    assert resp.status_code == 200
    assert _catalog(db_session, Subspecialty) == {"Echocardiography"}
    tag, links = _subspecialty_links(db_session, ids)
    assert tag == ids["echocardiography"]
    assert links == {(ids["first"], ids["echocardiography"]), (ids["second"], ids["echocardiography"])}
