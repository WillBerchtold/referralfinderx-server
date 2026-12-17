"""A heading or a cell that says no (app/list_import.py, app/list_load.py): an insurance column named for plans NOT
taken is never read as plans taken, whatever sent it, and yes/no cells that say no in words are a no.

Invented offices only: `.example` names and 555 numbers.
"""
from __future__ import annotations

import pytest

from app.list_import import says_not
from app.list_load import _number, _said, status_of
from app.models import Status

from .test_list_load import OWNER, _body, towns  # noqa: F401  (towns is a fixture)


@pytest.mark.parametrize("heading", [
    "Ins NOT accepted", "Not taking Medicaid", "No Medicaid", "Non-participating", "Doesn't take",
    "Won't accept", "Declined plans", "Excluded insurers", "All except", "Refuses Medicaid",
    "Medicaid - out of network", "OON plans", "Never accepted",
])
def test_a_heading_that_says_not(heading):
    assert says_not(heading)


@pytest.mark.parametrize("heading", [
    "Medicaid", "Takes Medicaid? (Y/N)", "Aetna Yes/No", "No-Fault", "Plan No.", "Notable Health Example",
    "Nonesuch Mutual Example", "Molina Medicaid",
])
def test_a_heading_that_does_not(heading):
    assert not says_not(heading)


def test_an_insurer_column_named_for_plans_not_taken_is_refused(client, seeded, towns):
    for name in ("Ins NOT accepted", "No Medicaid"):
        res = client.post("/list-import/preview", json=_body(["name", "town", "state", f"insurer:{name}"],
                                                               [["Harbor Example", "Warwick", "RI", "Y"]]),
                          headers=OWNER)
        assert res.status_code == 422, res.text
        assert "NOT taken" in res.text


@pytest.mark.parametrize("value", ["N - full until Feb", "not now", "not at this time", "no longer",
                                   "Not accepting until March", "full", "closed"])
def test_a_no_in_words_is_a_no(value):
    assert status_of(value, "new_patients") == Status.declined


@pytest.mark.parametrize("value", ["not sure", "?", "call", "Waitlist"])
def test_unclear_stays_unknown(value):
    assert status_of(value, "new_patients") == Status.unknown


@pytest.mark.parametrize("value", ["n/a", "N/A", "none", "-", "no fax", ""])
def test_a_phone_or_fax_with_no_digit_is_blank(value):
    assert _number(value) == ""


def test_a_number_or_a_street_is_kept_as_typed():
    assert _number("904-555-0107 ext 12") == "904-555-0107 ext 12"
    assert _said("5 Example Rd") == "5 Example Rd"
    assert _said(" N/A ") == ""
