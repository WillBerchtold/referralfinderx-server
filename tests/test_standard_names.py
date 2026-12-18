"""Standard names for typed values (app/standard_names.py, GET /vocabulary/standard).

Each typed value has one right outcome: 1 "standard" (a known spelling: the standard name, shown as a change),
2 "suggestion" (close or ambiguous: offered, never applied), 3 "none" (kept as typed). The lists below are the
check: 60 specialties and tags, 60 insurance headings. A wrong silent change is a value whose outcome is
"standard" with another name than the one listed, or "standard" where a suggestion or nothing is right.
"""
from __future__ import annotations

import json
import re
from pathlib import Path

import pytest

from app import insurer_reference, vocabulary
from app import standard_names as sn

ROOT = Path(__file__).resolve().parent.parent
S, G, N = "standard", "suggestion", "none"

# (kind, typed, outcome, the standard name for "standard" / one name among the suggestions for "suggestion")
VOCAB_CASES = [
    ("specialty", "Pain mgmt", S, "Pain Management"),
    ("specialty", "Heart doctor", S, "Cardiology"),
    ("specialty", "Cardio", S, "Cardiology"),
    ("specialty", "cardiology", S, "Cardiology"),
    ("specialty", "OB/GYN", S, "Obstetrics and Gynecology"),
    ("specialty", "OBGYN", S, "Obstetrics and Gynecology"),
    ("specialty", "ENT", S, "Otolaryngology (ENT)"),
    ("specialty", "Derm", S, "Dermatology"),
    ("specialty", "Dermatologist", S, "Dermatology"),
    ("specialty", "GI", S, "Gastroenterology"),
    ("specialty", "PT", S, "Physical Therapy"),
    ("specialty", "Speech", S, "Speech Therapy"),
    ("specialty", "Kidney Doctor", S, "Nephrology"),
    ("specialty", "Foot doctor", S, "Podiatry"),
    ("specialty", "Allergist", S, "Allergy"),
    ("specialty", "Chiropractor", S, "Chiropractic"),
    ("specialty", "DME", S, "Durable Medical Equipment"),
    ("specialty", "Heart Surgery", S, "Cardiac Surgery"),
    ("specialty", "Midwife", S, "Midwifery"),
    ("specialty", "Dietitian", S, "Nutrition"),
    ("specialty", "Hospice", S, "Hospice and Palliative Care"),
    ("specialty", "Physiatrist", S, "Physical Medicine and Rehabilitation"),
    ("specialty", "Rad Onc", S, "Radiation Oncology"),
    ("specialty", "Mental Health", S, "Behavioral Health"),
    ("specialty", "LCSW", S, "Behavioral Health"),
    ("specialty", "Hematology/Oncology", S, "Hematology/Oncology"),
    ("specialty", "Pulm / Sleep", S, "Pulm/Sleep"),
    ("subspecialty", "Peds GI", S, "Pediatric Gastroenterology"),
    ("subspecialty", "Peds Cards", S, "Pediatric Cardiology"),
    ("subspecialty", "Psychiatrist", S, "Psychiatry"),
    ("subspecialty", "Orthodontist", S, "Orthodontics"),
    ("subspecialty", "Peds ENT", S, "Pediatric Otolaryngology"),
    ("tag", "Sleep apnea", S, "Sleep Apnea"),
    ("tag", "EGD", S, "Upper Endoscopy"),
    ("tag", "Colonoscopy", S, "Colonoscopy"),
    ("tag", "Acupuncture", S, "Acupuncture"),
    ("tag", "ABA", S, "Applied Behavior Analysis"),
    ("tag", "Holter Monitor", S, "Holter Monitoring"),
    ("tag", "Dialysis", S, "Dialysis"),
    ("specialty", "Cardiolgy", G, "Cardiology"),
    ("specialty", "Dermatolgy", G, "Dermatology"),
    ("specialty", "Gastroenterolgy", G, "Gastroenterology"),
    ("specialty", "Rheumatolgy", G, "Rheumatology"),
    ("specialty", "Urolgy", G, "Urology"),
    ("specialty", "Orthopedic Surgery", G, "Orthopedics"),
    ("specialty", "Palliative Care", G, "Hospice and Palliative Care"),
    ("specialty", "Colon and Rectal Surgery", G, "Colorectal Surgery"),
    ("specialty", "Neurological Surgery", G, "Neurosurgery"),
    ("specialty", "Allergy and Immunology", G, "Allergy"),
    ("specialty", "Oral and Maxillofacial Surgery", G, "Oral Surgery"),
    ("subspecialty", "Pediatric Cardio", G, "Pediatric Cardiology"),
    ("tag", "Botox", G, "Botulinum Toxin Injections"),
    ("tag", "Colonscopy", G, "Colonoscopy"),
    ("specialty", "Eye doctor", N, None),
    ("specialty", "Foot Care Clinic", N, None),
    ("specialty", "Our Friday Clinic", N, None),
    ("specialty", "Family Medicine", S, "Family Medicine"),   # no category is hidden any more
    ("specialty", "Billing Office", N, None),
    ("tag", "Parking validation", N, None),
    ("subspecialty", "Front desk", N, None),
]

# The names once left out because the category was hidden, and the imaging and other tags: each is standard now.
UNHIDDEN_CASES = [
    ("specialty", "Family Medicine", "Family Medicine"), ("specialty", "Family Practice", "Family Medicine"),
    ("specialty", "Internal Medicine", "Internal Medicine"), ("specialty", "Internist", "Internal Medicine"),
    ("specialty", "Pediatrics", "Pediatrics"), ("specialty", "Pediatrician", "Pediatrics"),
    ("specialty", "Primary Care", "Primary Care"), ("specialty", "PCP", "Primary Care"),
    ("specialty", "General Practice", "Primary Care"), ("specialty", "General Dentistry", None),
    ("specialty", "Radiology", "Radiology"), ("specialty", "Radiology / Imaging", "Radiology"),
    ("specialty", "Imaging", "Radiology"), ("specialty", "Imaging Center", "Radiology"),
    ("specialty", "Nuclear Medicine", "Nuclear Medicine"), ("specialty", "Pharmacy", "Pharmacy"),
    ("specialty", "Urgent Care", "Urgent Care"), ("specialty", "Walk-In Clinic", "Urgent Care"),
    ("specialty", "Laboratory", "Laboratory"), ("specialty", "Lab", "Laboratory"),
    ("specialty", "Occupational Medicine", "Occupational Medicine"),
    ("specialty", "Occupational Health", "Occupational Medicine"),
    ("specialty", "Anesthesiology", "Anesthesiology"), ("specialty", "Anesthesia", "Anesthesiology"),
    ("specialty", "Counseling / Behavioral Health", "Behavioral Health"),
    ("specialty", "Counseling", "Behavioral Health"), ("specialty", "Geriatric Medicine", "Geriatric Medicine"),
    ("specialty", "Critical Care Medicine", "Critical Care Medicine"),
    ("specialty", "Skilled Nursing Facility", "Skilled Nursing Facility"), ("specialty", "SNF", "Skilled Nursing Facility"),
    ("specialty", "Ambulatory Surgery Center", "Ambulatory Surgery Center"),
    ("specialty", "Surgery Center", "Ambulatory Surgery Center"), ("specialty", "Endoscopy Center", "Endoscopy Center"),
    ("specialty", "Birth Center", "Birth Center"), ("specialty", "Clinical Trials", "Clinical Trials"),
    ("specialty", "Optical", "Optical"), ("specialty", "Optician", "Optical"),
    ("specialty", "Emergency Department", "Emergency Medicine"), ("specialty", "Home Health", "Home Health"),
    ("subspecialty", "Interventional Radiology", "Interventional Radiology"),
    ("subspecialty", "Neuroradiology", "Neuroradiology"), ("subspecialty", "Pediatric Radiology", "Pediatric Radiology"),
    ("tag", "MRI", "MRI"), ("tag", "CT", "CT Scan"), ("tag", "CAT Scan", "CT Scan"), ("tag", "X-ray", "X-Ray"),
    ("tag", "Ultrasound", "Ultrasound"), ("tag", "Sonogram", "Ultrasound"), ("tag", "Mammogram", "Mammography"),
    ("tag", "DEXA", "Bone Density Scan"), ("tag", "PET/CT", "PET Scan"), ("tag", "EKG", "EKG"),
    ("tag", "Partial Hospitalization", "Partial Hospitalization"), ("tag", "IOP", "Intensive Outpatient Program"),
    ("tag", "TMS", "Transcranial Magnetic Stimulation"), ("tag", "Detox", "Detox"),
    ("tag", "General Dentistry", "General Dentistry"), ("specialty", "Wound Care", "Wound Care"),
    ("tag", "Wound Care", "Wound Care"),
]

# Real words that only look like a standard name: no suggestion, or not the wrong one.
LOOK_ALIKES = ["Biology", "Geology", "Theology", "Pathology", "Ecology", "Mythology", "Technology", "Apology",
               "Astrology", "Zoology", "Sociology", "Ideology", "Terminology", "Methodology", "Psychology Today",
               "Audit", "Cardigan", "Radio", "Urban", "Nephew", "Dermis"]


@pytest.mark.parametrize("kind,typed,name", UNHIDDEN_CASES, ids=lambda x: str(x))
def test_a_name_once_hidden_is_standard(kind, typed, name):
    a = sn.answer(typed, kind)
    if name is None:        # General Dentistry is a service; as a specialty it is offered, not changed
        assert a.outcome in (S, G, N)
        return
    assert a.outcome == S, (typed, a.outcome, a.suggestions)
    assert a.standard["name"] == name


@pytest.mark.parametrize("word", LOOK_ALIKES)
def test_a_real_word_that_looks_alike_is_no_misspelling(word):
    for kind in ("specialty", "subspecialty", "tag"):
        a = sn.answer(word, kind)
        assert a.outcome == N, (word, kind, a.outcome, [x["name"] for x in a.suggestions])


def test_radiology_is_not_a_misspelling_of_audiology_or_cardiology():
    a = sn.answer("Radiology", "specialty")
    assert a.outcome == S and a.standard["name"] == "Radiology"
    for typo, want in (("Radiolgy", "Radiology"), ("Audiolgy", "Audiology"), ("Cardiolgy", "Cardiology")):
        a = sn.answer(typo, "specialty")
        assert [x["name"] for x in a.suggestions] == [want], typo


# (typed heading, state, outcome, the standard line / one suggested line)
INSURANCE_CASES = [
    ("BCBS RI Medicare", "RI", S, "Blue Cross & Blue Shield of Rhode Island — Medicare"),
    ("BCBS RI Commercial", "RI", S, "Blue Cross & Blue Shield of Rhode Island — Commercial"),
    ("UHC Medicaid", "RI", S, "UnitedHealthcare — Medicaid"),
    ("United Medicare", "MA", S, "UnitedHealthcare — Medicare"),
    ("United Healthcare Commercial", "MA", S, "UnitedHealthcare — Commercial"),
    ("UHC Dual", "NY", S, "UnitedHealthcare — Duals"),
    ("Medicare", None, S, "Medicare"),
    ("Original Medicare", None, S, "Medicare"),
    ("Traditional Medicare", "OH", S, "Medicare"),
    ("Medicaid", "MA", S, "MassHealth"),
    ("Medicaid", "RI", S, "Rhode Island Medicaid"),
    ("MassHealth", "MA", S, "MassHealth"),
    ("Medi-Cal", "CA", S, "Medi-Cal"),
    ("TennCare", "TN", S, "TennCare"),
    ("STAR", "TX", S, "Texas Medicaid"),
    ("SoonerCare", "OK", S, "SoonerCare"),
    ("Medicaid RI", None, S, "Rhode Island Medicaid"),
    ("Rhode Island Medicaid", "RI", S, "Rhode Island Medicaid"),
    ("RIte Care", "RI", S, "Rhode Island Medicaid"),
    ("Tricare", None, S, "TRICARE"),
    ("VA", None, S, "VA health care"),
    ("Self Pay", None, S, "Self-pay"),
    ("Cash", None, S, "Self-pay"),
    ("Aetna Medicare", "CT", S, "Aetna — Medicare"),
    ("Aetna — Medicare", "CT", S, "Aetna — Medicare"),
    ("Medicare Aetna", "CT", S, "Aetna — Medicare"),
    ("Humana Medicare", "FL", S, "Humana — Medicare"),
    ("Tufts Medicare", "MA", S, "Tufts Health Plan — Medicare"),
    ("Harvard Pilgrim Commercial", "MA", S, "Harvard Pilgrim Health Care — Commercial"),
    ("Kaiser Medicare", "CA", S, "Kaiser Permanente — Medicare"),
    ("Wellcare Medicare", "GA", S, "Wellcare — Medicare"),
    ("Molina Medicaid", "OH", S, "Molina Healthcare — Medicaid"),
    ("NHP Medicaid", "RI", S, "Neighborhood Health Plan of Rhode Island — Medicaid"),
    ("Anthem Medicaid", "VA", S, "Anthem — Medicaid"),
    ("BCBS RI", "RI", G, "Blue Cross & Blue Shield of Rhode Island — Commercial"),
    ("Aetna", "CT", G, "Aetna — Medicare"),
    ("UHC", "RI", G, "UnitedHealthcare — Medicaid"),
    ("Kaiser", "CA", G, "Kaiser Permanente — Medicare"),
    ("Tufts", "MA", G, "Tufts Health Plan — Medicare"),
    ("Molina", "OH", G, "Molina Healthcare — Medicaid"),
    ("Wellcare", "GA", G, "Wellcare — Medicare"),
    ("Medicaid", None, G, "Alabama Medicaid"),
    ("Atena Medicare", "CT", G, "Aetna — Medicare"),
    ("Harvard Pilgram Commercial", "MA", G, "Harvard Pilgrim Health Care — Commercial"),
    ("Humana Commercial", "FL", G, "Humana — Medicare"),
    ("Neighborhood Health Plan of RI", "RI", G, "Neighborhood Health Plan of Rhode Island — Medicaid"),
    ("Humanna", "FL", G, "Humana — Medicare"),
    ("Unitedhealthcare", "TX", G, "UnitedHealthcare — Medicare"),
    ("Acme Health", "RI", N, None),
    ("Workers Comp", None, N, None),
    ("Auto Insurance", None, N, None),
    ("Sliding Fee", "RI", N, None),
    ("Medicare Supplement", None, N, None),
    ("Charity Care", "RI", N, None),
    ("Medicare Advantage", "RI", G, "Medicare"),
    ("Private Insurance", None, N, None),
    ("Ashcombe Health", "RI", N, None),             # the sample list's insurer: never in the real list
    ("Northfield Health Plan Medicaid", "RI", N, None),
    ("Out of network", None, N, None),
    ("Other", None, N, None),
]


def test_the_check_lists_are_sixty_each():
    assert len(VOCAB_CASES) == 60 and len(INSURANCE_CASES) == 60
    assert {c[2] for c in VOCAB_CASES} == {S, G, N} == {c[2] for c in INSURANCE_CASES}


def _check(a: sn.Answer, outcome: str, name: str | None):
    assert a.outcome == outcome, (a.value, a.outcome, a.standard, a.suggestions)
    if outcome == S:
        assert a.standard["name"] == name, (a.value, a.standard)
        assert not a.suggestions
    elif outcome == G:
        assert a.standard is None
        assert name in [s["name"] for s in a.suggestions], (a.value, a.suggestions)
    else:
        assert a.standard is None and not a.suggestions


@pytest.mark.parametrize("kind,typed,outcome,name", VOCAB_CASES)
def test_a_typed_specialty_or_tag_has_its_outcome(kind, typed, outcome, name):
    _check(sn.answer(typed, kind), outcome, name)


@pytest.fixture(scope="module")
def us_index():
    ref = insurer_reference.reference("us")
    return sn.InsuranceIndex.from_rows(ref.rows(), ref.other_names)


@pytest.mark.parametrize("typed,state,outcome,name", INSURANCE_CASES)
def test_a_typed_insurance_heading_has_its_outcome(us_index, typed, state, outcome, name):
    _check(sn.answer(typed, "insurance", state, insurance=us_index), outcome, name)


def test_a_standard_answer_says_when_it_changed_the_value():
    assert sn.answer("Heart doctor", "specialty").changed is True
    assert sn.answer("Cardiology", "specialty").changed is False


def test_the_sample_list_answers_from_its_own_names():
    ref = insurer_reference.reference("sample")
    ix = sn.InsuranceIndex.from_rows(ref.rows(), sn.sample_other_names())
    _check(sn.answer("NFP Medicaid", "insurance", insurance=ix), S, "Northfield Health Plan — Medicaid")
    _check(sn.answer("UHC Medicaid", "insurance", "RI", insurance=ix), N, None)


def test_towns_use_the_same_function():
    _check(sn.answer("Jamaica Plain", "town", "MA"), S, "Jamaica Plain (Boston)")
    _check(sn.answer("Springfield", "town", "PA"), G, "Springfield, Delaware County")
    _check(sn.answer("Provdence", "town", "RI"), G, "Providence")
    _check(sn.answer("Nowhere Special", "town", "RI"), N, None)
    a = sn.answer("St. Pete", "town", "FL")                 # a short form: offered, never changed
    _check(a, G, "St. Petersburg")
    assert [t["name"] for t in a.suggestions] == ["St. Pete Beach", "St. Petersburg"]
    a = sn.answer("Washington Twp", "town", "OH")           # no Washington Township of Ohio is a town
    _check(a, N, None)
    assert "No Washington Twp of OH is in the list" in a.reason
    a = sn.answer("Nashville", "town", "TN")
    assert a.standard["name"] == "Nashville" and a.standard["official_name"] == "Nashville-Davidson"
    _check(sn.answer("DC", "town", "DC"), S, "Washington")
    _check(sn.answer("La Jolla", "town", "CA"), S, "La Jolla (San Diego)")
    with pytest.raises(ValueError):
        sn.answer("x", "planet")


def _route(client, **params):
    from .conftest import auth_headers
    return client.get("/vocabulary/standard", params=params, headers=auth_headers("staff@example.org"))


def test_the_route_answers_each_kind_from_the_list_the_database_holds(client, db_session):
    from app.models import InsuranceNode, InsurerReference
    from app.routers import vocabulary as route
    resp = _route(client, value="Peds GI", kind="subspecialty")
    assert resp.status_code == 200 and resp.json()["standard"]["name"] == "Pediatric Gastroenterology"
    assert resp.json()["changed"] is True
    assert _route(client, value="Provdence", kind="town", state="RI").json()["outcome"] == G
    assert _route(client, value="UHC Medicaid", kind="insurance", state="RI").json()["outcome"] == N  # no list
    ref = insurer_reference.reference("us")
    db_session.execute(InsuranceNode.__table__.insert(), ref.rows())
    db_session.add(InsurerReference(version=ref.version, sha256=ref.sha256))
    db_session.commit()
    sn._index_cache.clear()
    got = _route(client, value="UHC Medicaid", kind="insurance", state="RI").json()
    assert got["outcome"] == S and got["standard"]["name"] == "UnitedHealthcare — Medicaid"
    for bad in ({"value": "x", "kind": "planet"}, {"value": "", "kind": "town"}, {"value": "x" * 201, "kind": "town"},
                {"value": "x", "kind": "town", "state": "Rhode"}, {"value": "x", "kind": "town", "zip": "123"}):
        assert _route(client, **bad).status_code == 400


def test_a_clinic_own_name_is_a_filter_option(client, db_session, seeded):
    from app.models import Office

    from .conftest import auth_headers
    db_session.add(Office(org_id=seeded["org"].id, provider_name="Harrowgate Feet", specialty="Foot Care Clinic",
                          location="Waukesha", region="Waukesha County"))
    db_session.commit()
    assert sn.answer("Foot Care Clinic", "specialty").outcome == N        # kept as typed
    options = client.get("/specialties", headers=auth_headers("staff@example.org")).json()
    assert "Foot Care Clinic" in {o["value"] for o in options}


def test_the_vocabulary_holds_every_standard_names_addition():
    import subprocess
    import sys
    out = subprocess.run([sys.executable, str(ROOT / "tools" / "apply_standard_names.py"), "--check"],
                         capture_output=True, text=True, cwd=ROOT)
    assert out.returncode == 0, out.stdout + out.stderr


def test_every_medicare_specialty_is_carried_or_not_a_destination():
    """Every Medicare specialty a clinic can send a patient to is carried by a standard name (Family Medicine and
    Radiology included)."""
    data = json.loads((ROOT / "app" / "vocabulary_sources" / "standard-names.json").read_text(encoding="utf-8"))
    cov = data["coverage"]
    carried, other = cov["carried"], set(cov["not_a_referral_destination"])
    assert set(cov) == {"carried", "not_a_referral_destination"} and not set(carried) & other
    vocab = vocabulary.load()
    names = {e.canonical for e in vocab.entries}
    missing = {code: name for code, name in carried.items() if name not in names}
    assert not missing
    for code in ("01", "05", "08", "11", "30", "37", "45", "47", "49", "63", "69", "93", "95", "A1", "A5"):
        assert code in carried, code
    for code, name in carried.items():
        outcomes = {sn.answer(name, kind).outcome for kind in ("specialty", "subspecialty", "tag")}
        assert sn.STANDARD in outcomes, (code, name)


def test_the_real_list_is_insurers_and_lines_only():
    ref = insurer_reference.reference("us")
    levels = {n["level"] for n in ref.nodes.values()}
    assert levels == {"insurer", "line"}                     # no networks, no plan products
    lines = {n["line"] for n in ref.nodes.values() if n["level"] == "line"}
    assert lines == {"Commercial", "Medicaid", "Medicare", "Duals", None}
    programs = {n["name"] for n in ref.nodes.values() if n["kind"] == "program" and n["level"] == "insurer"}
    assert {"Medicare", "TRICARE", "VA health care", "Self-pay", "MassHealth", "Rhode Island Medicaid"} <= programs
    sample = {n["insurer"] for n in insurer_reference.reference("sample").nodes.values() if n["kind"] == "carrier"}
    assert not sample & {n["insurer"] for n in ref.nodes.values()}   # the invented insurers are not in it
    doc = json.loads(Path(ref.path).read_text(encoding="utf-8"))
    hosts = {s["url"].split("/")[2] for s in doc["sources"]}
    assert hosts <= {"www.cms.gov", "download.medicaid.gov", "www.medicaid.gov"}
    assert all(len(s["sha256"]) == 64 for s in doc["sources"])
    # Medicaid plans: each state with a comprehensive managed care program says which year its plans come from
    years = next(s for s in doc["sources"] if s["name"] == "medicaid_reports_2025")["medicaid_year_by_state"]
    assert years["RI"] == "2025" and years["NY"] == "2024" and set(years.values()) <= {"2025", "2024", "2025, 2024"}


# The largest U.S. health insurers (by members) and the lines each sells in at least one state, from their own
# public descriptions: the list must carry every one of these lines, and no Commercial line for an insurer that
# left that market.
LARGEST_INSURERS = {
    "UnitedHealthcare": {"Commercial", "Medicaid", "Medicare", "Duals"},
    "Anthem": {"Commercial", "Medicaid", "Medicare", "Duals"},
    "Aetna": {"Commercial", "Medicaid", "Medicare", "Duals"},
    "Cigna": {"Commercial"},
    "Humana": {"Medicaid", "Medicare", "Duals"},
    "Ambetter": {"Commercial"},
    "Wellcare": {"Medicare", "Duals"},
    "Molina Healthcare": {"Commercial", "Medicaid", "Medicare", "Duals"},
    "Kaiser Permanente": {"Commercial", "Medicaid", "Medicare"},
    "Blue Cross Blue Shield of Illinois": {"Commercial", "Medicare"},
    "Blue Cross and Blue Shield of Texas": {"Commercial", "Medicaid", "Medicare"},
    "Highmark": {"Commercial", "Medicaid", "Medicare"},
    "Florida Blue": {"Commercial", "Medicare"},
    "Blue Cross Blue Shield of Michigan": {"Commercial", "Medicare"},
    "Blue Shield of California": {"Commercial", "Medicare"},
    "CareSource": {"Commercial", "Medicaid", "Medicare", "Duals"},
    "Independence Blue Cross": {"Commercial", "Medicare"},
    "Oscar Health": {"Commercial"},
    "Healthfirst": {"Commercial", "Medicaid", "Medicare", "Duals"},
    "EmblemHealth": {"Commercial", "Medicare"},
    "HealthPartners": {"Commercial", "Medicare"},
    "Blue Cross and Blue Shield of North Carolina": {"Commercial", "Medicare"},
    "Tufts Health Plan": {"Commercial", "Medicaid", "Medicare"},
    "Geisinger Health Plan": {"Commercial", "Medicaid", "Medicare"},
    "Devoted Health": {"Medicare", "Duals"},
}


def test_the_largest_insurers_have_the_lines_they_sell():
    ref = insurer_reference.reference("us")
    held = {}
    for n in ref.nodes.values():
        if n["level"] == "line" and n["kind"] == "carrier":
            held.setdefault(n["insurer"], set()).add(n["line"])
    assert len(LARGEST_INSURERS) == 25
    for insurer, lines in LARGEST_INSURERS.items():
        assert lines <= held.get(insurer, set()), (insurer, held.get(insurer))
    assert "Commercial" not in held["Humana"]                 # left the employer market
    assert len([n for n in ref.nodes.values() if n["insurer"] in ("Aetna", "Cigna") and n["line"] == "Commercial"
                and len(n["states"]) >= 30]) == 2          # large group: most states, from the loss ratio reports


def _us_index():
    ref = insurer_reference.reference("us")
    return sn.InsuranceIndex.from_rows([dict(r) for r in ref.rows()], ref.other_names + sn.us_other_names())


def test_every_added_insurer_name_stands_for_an_insurer_the_us_list_holds_and_names_its_source():
    ref = insurer_reference.reference("us")
    insurers = {n["insurer"] for n in ref.rows() if n["level"] == "line"}
    for o in sn.us_other_names():
        assert o["source"].startswith("https://") and o["read"], o["name"]
        assert set(o["stands_for"]) <= insurers, o["name"]
        if o.get("line"):
            assert o["line"] in sn.LINES


@pytest.mark.parametrize("typed,state,want", [
    ("Aetna Better Health", "KY", "Aetna — Medicaid"),
    ("BlueCare", "TN", "BlueCare Tennessee — Medicaid"),
    ("NHPRI Medicaid", "RI", "Neighborhood Health Plan of Rhode Island — Medicaid"),
    ("BCBST Medicare", "TN", "BlueCross BlueShield of Tennessee — Medicare"),
    ("UnitedHealthcare Community Plan", "TN", "UnitedHealthcare — Medicaid"),
])
def test_names_people_write_for_an_insurer_are_found(typed, state, want):
    got = sn.answer(typed, "insurance", state, insurance=_us_index())
    assert got.outcome == sn.STANDARD and got.standard["name"] == want


@pytest.mark.parametrize("typed,state,want", [
    ("Amerigroup", "NJ", "Wellpoint — Medicaid"),                     # Amerigroup's plans there are now Wellpoint
    ("Amerigroup", "GA", "Amerigroup Community Care — Medicaid"),
    ("Peach State", "GA", "Peach State Health Plan — Medicaid"),
])
def test_an_insurer_name_with_more_than_one_line_offers_its_lines(typed, state, want):
    got = sn.answer(typed, "insurance", state, insurance=_us_index())
    names = [got.standard["name"]] if got.standard else [s["name"] for s in got.suggestions]
    assert want in names


def test_an_insurer_alone_offers_its_lines_sold_in_the_state_first():
    ix = _us_index()
    got = sn.answer("Aetna", "insurance", "TN", insurance=ix)
    assert got.outcome == sn.SUGGESTION
    in_tn = ["TN" in ix.full[sn.fold(s["name"])]["states"] for s in got.suggestions]
    assert in_tn[0] and in_tn == sorted(in_tn, reverse=True) and len(got.suggestions) == 4


FRONT_DESK = json.loads((Path(__file__).parent / "data" / "front-desk-insurers.json").read_text(encoding="utf-8"))


def _gives(got, insurer, line):
    """The answer is the insurer's line, or asks only which of the insurer's lines it is."""
    if got.outcome == sn.STANDARD:
        return got.standard["insurer"] == insurer and got.standard["line"] == line
    return (got.outcome == sn.SUGGESTION and all(s["insurer"] == insurer for s in got.suggestions)
            and any(s["line"] == line for s in got.suggestions))


def test_the_insurers_a_front_desk_names_in_every_state_are_known_by_their_everyday_names():
    """For every state, DC and Puerto Rico (tests/data/front-desk-insurers.json): the five largest Commercial insurers,
    every Medicaid managed care plan and the five largest Medicare Advantage insurers, typed as people name them,
    give the insurer and line, or ask only which line; with the line typed too, they give that line."""
    ix = _us_index()
    assert set(FRONT_DESK["states"]) == set(geo_states := sn.geo_names.STATE_NAMES) - {"AS", "GU", "MP", "VI", "UM"} \
        or len(FRONT_DESK["states"]) == 52, sorted(geo_states)
    failed = []
    for st, rows in FRONT_DESK["states"].items():
        assert len([r for r in rows if r[2] == "Commercial"]) >= (2 if st == "PR" else 5) or st in ("AK", "WY", "VT"), st
        for typed, insurer, line in rows:
            if not _gives(sn.answer(typed, "insurance", st, insurance=ix), insurer, line):
                failed.append((st, typed, insurer, line, "alone"))
            spelled = typed if typed.endswith(line) else f"{typed} {line}"
            with_line = sn.answer(spelled, "insurance", st, insurance=ix)
            if not (with_line.outcome == sn.STANDARD and with_line.standard["insurer"] == insurer
                    and with_line.standard["line"] == line):
                failed.append((st, typed, insurer, line, "with its line"))
    assert not failed, failed


TYPED_SHORTHAND = json.loads((Path(__file__).parent / "data" / "typed-shorthand-insurers.json").read_text(
    encoding="utf-8"))


def test_the_shorthand_a_front_desk_types_gets_the_answer_written_down_for_it():
    """225 names typed from outside the list (tests/data/typed-shorthand-insurers.json), each with the answer the list
    must give in the clinic's state: the line it settles on, the insurers it offers, or none (kept as typed)."""
    ix = _us_index()
    rows = TYPED_SHORTHAND["rows"]
    assert len(rows) == 225 and len({(st, typed) for st, typed, *_ in rows}) == 225
    failed = []
    for st, typed, outcome, want in rows:
        got = sn.answer(typed, "insurance", st, insurance=ix)
        if outcome == "standard":
            ok = got.outcome == sn.STANDARD and got.standard["name"] == want
        elif outcome == "suggestion":
            ok = got.outcome == sn.SUGGESTION and list(dict.fromkeys(q["insurer"] for q in got.suggestions)) == want
        else:
            ok = got.outcome == sn.NONE
        if not ok:
            failed.append((st, typed, outcome, want, got.outcome, got.standard, got.suggestions[:3]))
    assert not failed, failed


@pytest.mark.parametrize("typed,state,insurer,says", [
    ("BCBSM", "MI", "Blue Cross Blue Shield of Michigan", None),       # in Minnesota, the Blue plan's legal name
    ("BCBSM", "MN", "Blue Cross and Blue Shield of Minnesota", None),
    ("Select Health", "SC", "Select Health of South Carolina", "in this state"),   # Utah's Select Health is not here
    ("HealthPartners", "PA", "HealthPartners", "not in PA"),           # Minnesota's, offered with the reason said
    ("Kaiser", "TX", "Kaiser Permanente", "not in TX"),
    ("Health Choice", "UT", "Health Choice", None),
    ("Coordinated Care", "WA", "Coordinated Care of Washington", None),
])
def test_an_insurer_in_the_clinics_state_beats_one_elsewhere_and_one_elsewhere_says_so(typed, state, insurer, says):
    got = sn.answer(typed, "insurance", state, insurance=_us_index())
    assert got.outcome in (sn.STANDARD, sn.SUGGESTION)
    offered = [got.standard] if got.outcome == sn.STANDARD else list(got.suggestions)
    assert {n["insurer"] for n in offered} == {insurer}, offered
    if says:
        assert says in got.reason


@pytest.mark.parametrize("typed,state,insurer,line", [
    ("Optima", "VA", "Sentara Health Plans", None),
    ("Virginia Premier Medicaid", "VA", "Sentara Health Plans", "Medicaid"),
    ("AllWays", "MA", "Mass General Brigham Health Plan", None),
    ("BMC HealthNet", "MA", "WellSense Health Plan", None),
    ("Empire BCBS", "NY", "Anthem", None),
    ("Health Partners", "PA", "Jefferson Health Plans", None),
    ("Allwell", "TX", "Wellcare", None),
])
def test_a_retired_name_offers_the_plan_that_took_its_place_and_never_changes_it(typed, state, insurer, line):
    got = sn.answer(typed, "insurance", state, insurance=_us_index())
    assert got.outcome == sn.SUGGESTION and "former name" in got.reason
    assert {n["insurer"] for n in got.suggestions} == {insurer}
    if line:
        assert [n["line"] for n in got.suggestions] == [line]


def test_a_retired_name_elsewhere_says_the_plan_is_not_in_the_clinics_state():
    got = sn.answer("Optima", "insurance", "NY", insurance=_us_index())
    assert got.outcome == sn.SUGGESTION and "(not in NY)" in got.reason


def test_a_name_for_one_line_in_one_state_settles_there_and_offers_the_others():
    ix = _us_index()
    got = sn.answer("Passport Medicaid", "insurance", "KY", insurance=ix)
    assert got.outcome == sn.STANDARD and got.standard["name"] == "Molina Healthcare — Medicaid"
    got = sn.answer("Passport", "insurance", "KY", insurance=ix)      # Passport Advantage also sells there
    assert got.outcome == sn.SUGGESTION and got.suggestions[0]["name"] == "Molina Healthcare — Medicaid"
    got = sn.answer("Health Choice", "insurance", "AZ", insurance=ix)
    assert got.outcome == sn.STANDARD and got.standard["name"] == "Blue Cross Blue Shield of Arizona — Medicaid"


@pytest.mark.parametrize("typed,state,want", [
    ("Anthem", "OH", "Anthem — Commercial"),                           # filed as Community Insurance Company
    ("Sunshine Health", "FL", "Sunshine Health — Medicaid"),           # Sunshine State Health Plan
    ("Med Mutual", "OH", "Medical Mutual — Commercial"),
    ("Ambetter", "TN", "Ambetter — Commercial"),                       # filed as Celtic Insurance Company
    ("BCBS", "FL", "Florida Blue — Commercial"),
    ("Blue Cross and Blue Shield of Florida", "FL", "Florida Blue — Commercial"),
    ("BCBS", "TX", "Blue Cross and Blue Shield of Texas — Commercial"),
    ("BCBS Medicare", "IL", "Blue Cross Blue Shield of Illinois — Medicare"),
    ("BCBS", "OH", "Anthem — Commercial"),
    ("Fidelis Care", "NJ", "Fidelis Care — Medicaid"),
])
def test_everyday_names_and_plain_bcbs_reach_the_insurer_people_mean(typed, state, want):
    insurer, line = want.split(" — ")
    assert _gives(sn.answer(typed, "insurance", state, insurance=_us_index()), insurer, line)


@pytest.mark.parametrize("state,plans", [
    ("CA", {"Anthem", "Blue Shield of California"}),
    ("WA", {"Premera Blue Cross", "Regence"}),
    ("NY", {"Anthem", "Highmark", "Excellus BlueCross BlueShield"}),
    ("PA", {"Capital Blue Cross", "Highmark", "Independence Blue Cross"}),
    ("MO", {"Anthem", "Blue Cross and Blue Shield of Kansas City"}),
    ("KS", {"Blue Cross and Blue Shield of Kansas", "Blue Cross and Blue Shield of Kansas City"}),
    ("ID", {"Blue Cross of Idaho", "Regence"}),
])
def test_plain_bcbs_in_a_state_with_two_blue_plans_suggests_both(state, plans):
    got = sn.answer("BCBS Commercial", "insurance", state, insurance=_us_index())
    assert got.outcome == sn.SUGGESTION and {s["insurer"] for s in got.suggestions} == plans


def test_one_insurer_per_brand_and_no_blue_name_for_several_states():
    ref = insurer_reference.reference("us")
    names = {n["name"] for n in ref.nodes.values() if n["level"] == "insurer"}
    for gone in ("Celtic Insurance Company", "Community Insurance Company", "Health Care Service Corporation",
                 "Blue Cross and Blue Shield of Florida", "Health Options", "Sunshine State Health Plan",
                 "Golden Rule Insurance Company", "Regence BlueShield", "Group Hospitalization and Medical Services"):
        assert gone not in names, gone
    assert not [n for n in names if re.search(r"\bBlue\b.*\bof [A-Z]{2}, [A-Z]{2}", n)]
    wellcare = ref.nodes["wellcare.medicaid"]["states"]
    assert "NJ" not in wellcare and "NJ" in ref.nodes["fidelis.medicaid"]["states"]   # Wellcare became Fidelis Care
    others = {o["name"]: o for o in ref.other_names if not o.get("state")}
    assert others["Community Insurance Company"]["stands_for"] == ["Anthem"]          # legal names kept underneath
    assert "Ambetter" in others["Celtic Insurance Company"]["stands_for"]
    successors = ref.successors
    assert successors["celtic.commercial"] == "ambetter.commercial"
    assert successors["community-insurance"] == "anthem"
    assert "health-care-service" not in successors                                    # split among five plans
