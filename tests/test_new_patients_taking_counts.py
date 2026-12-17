"""`new_patients_taking` (accepted only) in the filter-counts chip counts and the route answer.

Fictional data only.
"""
from __future__ import annotations

import pytest

from app import filter_counts as fc
from app.models import Office, Status

from .test_filter_counts import worlds  # noqa: F401 -- fixture by name


# ---------------------------------------------------------------------------
# new_patients_taking.
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("which", ["held", "wide"])
@pytest.mark.parametrize("show_unknown", [True, False])
def test_new_patients_taking_counts_accepted_only(db_session, worlds, which, show_unknown):  # noqa: F811
    """The offices in scope whose new_patients is accepted, under the page's toggles."""
    org_id = worlds[which]["org"].id
    for include_closed in (False, True):
        got = fc.filter_counts(db_session, org_id, show_unknown=show_unknown, include_closed=include_closed)
        base = fc.empty_query(show_unknown=show_unknown, include_closed=include_closed)
        ids = {oid for (oid,) in fc.matching_offices(db_session, org_id, base, Office.id).all()}
        accepted = {oid for (oid,) in db_session.query(Office.id).filter(
            Office.id.in_(ids), Office.new_patients == Status.accepted).all()}
        assert got["new_patients_taking"] == len(accepted)
        assert "new_patients_taking" in got


def test_the_number_and_the_route(client, db_session, worlds):  # noqa: F811
    """By hand in the held clinic (accepted among the open offices, the Primary Care one included: nothing is
    hidden by default), and in the route answer."""
    from .conftest import auth_headers
    w = worlds["held"]
    got = fc.filter_counts(db_session, w["org"].id)
    assert got["new_patients"] == 4 and got["new_patients_taking"] == 2
    assert fc.filter_counts(db_session, w["org"].id, include_closed=True)["new_patients_taking"] == 3
    body = client.get("/directory/filter-counts", headers=auth_headers("fc-held-lite@example.org")).json()
    assert body["new_patients_taking"] == 2 and "new_patients" in body
