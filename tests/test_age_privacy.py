"""Keeping the patient's age private: a saved filter or payload never carries
an exact age, and no refusal text contains the submitted value."""
import json

import pytest

from ._age_helpers import STAFF, STEWARD

REFUSAL = "Saved searches keep Child or Adult only, never an exact age."
MARKER = "4071"   # an exact age in months nobody would type by accident


@pytest.mark.parametrize("filters", [
    {"age_from_months": MARKER},
    {"age_under_months": MARKER},
    {"age_from_months": 84, "age_under_months": 96},
    {"patient_age": MARKER},
    {"age_band": MARKER},
    {"age_band": "teen"},
    {"specialty": ["Cardiology"], "nested": {"age_from_months": MARKER}},
])
def test_a_saved_filter_with_an_exact_age_is_refused_on_create_and_update(client, seeded, filters):
    r = client.post("/saved-filters", json={"name": "Aged", "filters": filters}, headers=STAFF)
    assert r.status_code == 400
    assert r.json()["detail"] == REFUSAL
    assert MARKER not in r.text

    ok = client.post("/saved-filters", json={"name": "Plain", "filters": {"spanish": True}}, headers=STAFF)
    assert ok.status_code == 201
    r = client.patch(f"/saved-filters/{ok.json()['id']}", json={"filters": filters}, headers=STAFF)
    assert r.status_code == 400
    assert r.json()["detail"] == REFUSAL
    assert MARKER not in r.text
    # Nothing was written.
    listed = client.get("/saved-filters", headers=STAFF).json()
    assert [f["filters"] for f in listed] == [{"spanish": True}]


@pytest.mark.parametrize("band", ["child", "adult", None])
def test_a_saved_filter_keeps_the_band(client, seeded, band):
    r = client.post("/saved-filters", json={"name": "Band", "filters": {"age_band": band}}, headers=STAFF)
    assert r.status_code == 201, r.text
    assert r.json()["filters"] == {"age_band": band}


@pytest.mark.parametrize("params", [
    {"age_from_months": MARKER + "x"},
    {"age_from_months": MARKER},
    {"age_from_months": "84", "age_under_months": MARKER},
    {"age_from_months": "96", "age_under_months": "84"},
])
def test_no_refusal_text_contains_the_submitted_value(client, seeded, params):
    r = client.get("/offices", params=params, headers=STAFF)
    assert r.status_code == 400
    for value in params.values():
        if len(value) > 1:
            assert value not in r.text


def test_ages_payload_refusals_carry_no_value(client, seeded):
    o = seeded["offices"]["cardio_pdvc"]
    r = client.patch(f"/offices/{o.id}", json={"age_ranges": [{"min_age_months": int(MARKER) * 7,
                                                               "under_age_months": None}]},
                     headers=STEWARD)
    assert r.status_code == 400
    assert str(int(MARKER) * 7) not in r.text


def test_handler_strips_input_and_no_msg_carries_the_marker(client, seeded):
    """Regression guard on app/main.py's `_validation_exception_handler`:
    fails if that handler is removed or narrowed."""
    o = seeded["offices"]["cardio_pdvc"]
    r = client.patch(f"/offices/{o.id}", json={"age_ranges": f"marker-{MARKER}"}, headers=STEWARD)
    assert r.status_code == 422
    body = r.json()
    assert all("input" not in err for err in body["detail"])
    assert MARKER not in json.dumps(body)

    big = {"age_band": "child", "pad": f"marker-{MARKER}-" + "x" * 5000}
    r = client.post("/saved-filters", json={"name": "Too big", "filters": big}, headers=STAFF)
    assert r.status_code == 422
    body = r.json()
    assert all("input" not in err for err in body["detail"])
    assert MARKER not in json.dumps(body)
