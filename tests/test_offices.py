import pytest

from app.models import ChangeRequest, Office, Organization

from .conftest import auth_headers


def test_list_offices_requires_auth(client):
    resp = client.get("/offices")
    assert resp.status_code == 401


def test_staff_can_list_and_filter_offices(client, seeded):
    resp = client.get("/offices", params={"specialty": "cardiology"}, headers=auth_headers("staff@example.org"))
    assert resp.status_code == 200
    names = {o["provider_name"] for o in resp.json()}
    assert names == {"Dunholt Cardiology", "Rivenmoor Cardio"}


def test_filter_by_insurance_and_show_unknown(client, seeded):
    # Dunholt Cardiology declines NFP Medicaid, Rivenmoor accepts it.
    resp = client.get(
        "/offices", params={"insurances": "NFP Medicaid"}, headers=auth_headers("staff@example.org")
    )
    names = {o["provider_name"] for o in resp.json()}
    assert names == {"Rivenmoor Cardio"}


def test_filter_by_region(client, seeded):
    resp = client.get(
        "/offices", params={"locations": "Waukesha County"}, headers=auth_headers("staff@example.org")
    )
    assert len(resp.json()) == 2


def test_filter_adult_only_excludes_pedi_accepted(client, seeded):
    # `adult_only` is the
    # Adult chip. A Pedi-no office is `likely` for an adult; a mark-only
    # Pedi-yes office is `not_recorded` there, so it leaves the list with Show
    # unknown off and sits last, under the divider, with it on.
    resp = client.get("/offices", params={"adult_only": "true", "show_unknown": "false"},
                      headers=auth_headers("staff@example.org"))
    names = {o["provider_name"] for o in resp.json()}
    assert "Rivenmoor Cardio" not in names  # pedi=accepted
    assert "Dunholt Cardiology" in names
    resp = client.get("/offices", params={"adult_only": "true"}, headers=auth_headers("staff@example.org"))
    rows = [(o["provider_name"], o["age_match"]) for o in resp.json()]
    assert rows == [("Dunholt Cardiology", "likely"), ("Rivenmoor Cardio", "not_recorded")]


def test_subspecialty_filter_requires_all_selected(client, seeded, monkeypatch):
    # This pins the save path's own mechanics for a token off the list (what an
    # office already holding it, or a request filed earlier, still meets); the guard that refuses a
    # new one is pinned in tests/test_specialty_write_guard.py.
    monkeypatch.setattr("app.normalize_office.refuse_new_unknown_subspecialties", lambda *a, **k: None)
    o1 = seeded["offices"]["cardio_pdvc"]
    o2 = seeded["offices"]["cardio_cranston"]
    client.patch(f"/offices/{o1.id}", json={"subspecialty": "ADHD, Anxiety"}, headers=auth_headers("steward@example.org"))
    client.patch(f"/offices/{o2.id}", json={"subspecialty": "ADHD"}, headers=auth_headers("steward@example.org"))

    # One subspecialty selected -- either office offering it matches.
    resp = client.get("/offices", params={"subspecialties": "ADHD"}, headers=auth_headers("staff@example.org"))
    assert {o["provider_name"] for o in resp.json()} == {"Dunholt Cardiology", "Rivenmoor Cardio"}

    # Both subspecialties selected -- AND, not OR: only the office offering both matches.
    resp = client.get(
        "/offices", params=[("subspecialties", "ADHD"), ("subspecialties", "Anxiety")],
        headers=auth_headers("staff@example.org"),
    )
    assert {o["provider_name"] for o in resp.json()} == {"Dunholt Cardiology"}


def test_staff_cannot_directly_update_office(client, seeded):
    office_id = seeded["offices"]["cardio_pdvc"].id
    resp = client.patch(
        f"/offices/{office_id}", json={"phone": "262-555-0104"}, headers=auth_headers("staff@example.org")
    )
    assert resp.status_code == 403


def test_steward_can_directly_update_office_including_insurance(client, seeded):
    office_id = seeded["offices"]["cardio_pdvc"].id
    resp = client.patch(
        f"/offices/{office_id}",
        json={"phone": "262-555-0104", "insurance": {"Ashcombe Health": "declined"}},
        headers=auth_headers("steward@example.org"),
    )
    assert resp.status_code == 200
    body = resp.json()
    assert body["phone"] == "262-555-0104"
    assert body["insurance"]["Ashcombe Health"] == "declined"


def test_office_out_carries_created_at(client, seeded):
    office_id = seeded["offices"]["cardio_pdvc"].id
    resp = client.get(f"/offices/{office_id}", headers=auth_headers("staff@example.org"))
    assert resp.status_code == 200
    assert resp.json()["created_at"] is not None


def test_direct_edit_writes_an_applied_change_request_row(client, seeded, db_session):
    office_id = seeded["offices"]["cardio_pdvc"].id
    steward = seeded["users"]["steward"]
    resp = client.patch(
        f"/offices/{office_id}",
        json={"phone": "262-555-0104", "insurance": {"Ashcombe Health": "declined"}},
        headers=auth_headers("steward@example.org"),
    )
    assert resp.status_code == 200

    rows = db_session.query(ChangeRequest).filter(
        ChangeRequest.office_id == office_id, ChangeRequest.change_type == "direct_edit"
    ).all()
    assert len(rows) == 1
    cr = rows[0]
    assert cr.status == "Applied"
    assert cr.submitted_by == steward.id
    assert cr.processed_by == steward.id
    assert cr.processed_at is not None
    assert cr.payload == {"phone": "262-555-0104", "Ashcombe Health": "declined"}


def test_direct_edit_that_changes_nothing_writes_no_row(client, seeded, db_session):
    office_id = seeded["offices"]["cardio_pdvc"].id
    current = client.get(f"/offices/{office_id}", headers=auth_headers("steward@example.org")).json()

    resp = client.patch(
        f"/offices/{office_id}",
        json={"phone": current["phone"]},
        headers=auth_headers("steward@example.org"),
    )
    assert resp.status_code == 200

    rows = db_session.query(ChangeRequest).filter(
        ChangeRequest.office_id == office_id, ChangeRequest.change_type == "direct_edit"
    ).all()
    assert rows == []


def test_update_rejects_unknown_insurance_plan(client, seeded):
    office_id = seeded["offices"]["cardio_pdvc"].id
    resp = client.patch(
        f"/offices/{office_id}",
        json={"insurance": {"Not A Real Plan": "accepted"}},
        headers=auth_headers("steward@example.org"),
    )
    assert resp.status_code == 400


def test_update_caps_the_number_of_custom_entries(client, seeded):
    """PATCH /offices/{id}'s `custom` dict has a ceiling of its own, so a wide
    body does not run the whole door walk (`phi_guard.check_value`) before
    `_apply_insurance_and_custom` gets a chance to 400 on the first
    unrecognized column. Refused cheaply, before that walk, naming only the
    count -- never a key or value from the body."""
    office_id = seeded["offices"]["cardio_pdvc"].id
    from app.routers.offices import MAX_OFFICE_CUSTOM_ENTRIES

    wide = {f"col-{i}": "x" for i in range(MAX_OFFICE_CUSTOM_ENTRIES + 1)}
    resp = client.patch(
        f"/offices/{office_id}", json={"custom": wide}, headers=auth_headers("steward@example.org"),
    )
    assert resp.status_code == 400
    assert "col-" not in resp.text


def test_update_at_the_custom_entry_ceiling_still_reaches_the_unknown_column_400(client, seeded):
    """The cap itself is not what refuses an ordinary-sized request -- a body
    right at the ceiling still reaches the "unknown column" 400,
    not a false refusal from the cap."""
    office_id = seeded["offices"]["cardio_pdvc"].id
    from app.routers.offices import MAX_OFFICE_CUSTOM_ENTRIES

    at_ceiling = {f"col-{i}": "x" for i in range(MAX_OFFICE_CUSTOM_ENTRIES)}
    resp = client.patch(
        f"/offices/{office_id}", json={"custom": at_ceiling}, headers=auth_headers("steward@example.org"),
    )
    assert resp.status_code == 400
    assert "That custom column was not found." in resp.text


def test_results_are_ordered_deterministically(client, seeded):
    """Two identical searches must agree. Without ORDER BY the database is free
    to return rows in whatever order it finds convenient."""
    headers = auth_headers("staff@example.org")
    first = [o["id"] for o in client.get("/offices", params={"specialty": "cardiology"}, headers=headers).json()]
    second = [o["id"] for o in client.get("/offices", params={"specialty": "cardiology"}, headers=headers).json()]
    assert first == second
    names = [o["provider_name"] for o in client.get("/offices", params={"specialty": "cardiology"}, headers=headers).json()]
    assert names == sorted(names)


def test_sort_direction_and_column(client, seeded):
    headers = auth_headers("staff@example.org")
    asc = [o["provider_name"] for o in client.get(
        "/offices", params={"specialty": "cardiology", "sort": "provider_name", "direction": "asc"}, headers=headers
    ).json()]
    desc = [o["provider_name"] for o in client.get(
        "/offices", params={"specialty": "cardiology", "sort": "provider_name", "direction": "desc"}, headers=headers
    ).json()]
    assert asc == list(reversed(desc))


def test_unknown_sort_column_falls_back_instead_of_erroring(client, seeded):
    """The sort key is an allow-list lookup, so a stale or hostile value is
    ignored rather than reaching order_by."""
    headers = auth_headers("staff@example.org")
    resp = client.get("/offices", params={"sort": "'; DROP TABLE offices; --"}, headers=headers)
    assert resp.status_code == 200
    names = [o["provider_name"] for o in resp.json()]
    assert names == sorted(names)


def test_total_count_header_ignores_pagination(client, seeded):
    headers = auth_headers("staff@example.org")
    full = client.get("/offices", headers=headers)
    total = int(full.headers["X-Total-Count"])
    assert total == len(full.json())

    page = client.get("/offices", params={"limit": 1}, headers=headers)
    assert len(page.json()) == 1
    assert int(page.headers["X-Total-Count"]) == total


def test_offset_pages_without_repeating_rows(client, seeded):
    headers = auth_headers("staff@example.org")
    everything = [o["id"] for o in client.get("/offices", headers=headers).json()]
    paged = []
    for offset in range(0, len(everything), 2):
        paged += [o["id"] for o in client.get(
            "/offices", params={"limit": 2, "offset": offset}, headers=headers
        ).json()]
    assert paged == everything


def test_limit_is_capped(client, seeded):
    resp = client.get("/offices", params={"limit": 10_000}, headers=auth_headers("staff@example.org"))
    assert resp.status_code == 422


def test_default_limit_is_100_not_the_whole_directory(client, seeded, db_session):
    # An unfiltered /offices call must not hand out the whole directory by
    # default (MAX_LIMIT, 1000): a fuzzed-request scan would pull gigabytes.
    # The default caps a page at 100 while the true total still shows up in
    # X-Total-Count.
    from app.routers.offices import DEFAULT_LIMIT, MAX_LIMIT

    assert DEFAULT_LIMIT == 100
    assert DEFAULT_LIMIT < MAX_LIMIT

    org = seeded["org"]
    for i in range(DEFAULT_LIMIT + 50):
        db_session.add(Office(
            org_id=org.id, provider_name=f"Synthetic Clinic {i}", specialty="Cardiology",
            location="Waukesha", region="Waukesha County",
        ))
    db_session.commit()

    resp = client.get("/offices", headers=auth_headers("staff@example.org"))
    assert resp.status_code == 200
    assert len(resp.json()) == DEFAULT_LIMIT
    assert int(resp.headers["X-Total-Count"]) == DEFAULT_LIMIT + 50 + 2  # +2 from seeded()


def test_name_filter_is_server_side_and_paginates_with_the_rest(client, seeded):
    """Name filtering has to happen before LIMIT. Filtering a capped page in the
    browser instead would make anyone past the cap unfindable."""
    headers = auth_headers("staff@example.org")
    resp = client.get("/offices", params={"name": "cardio"}, headers=headers)
    assert resp.status_code == 200
    names = [o["provider_name"] for o in resp.json()]
    assert names, "expected at least one match for 'cardio'"
    assert all("cardio" in n.lower() for n in names)
    assert int(resp.headers["X-Total-Count"]) == len(names)


def test_name_filter_is_case_insensitive_and_partial(client, seeded):
    headers = auth_headers("staff@example.org")
    lower = client.get("/offices", params={"name": "rivenmoor"}, headers=headers).json()
    upper = client.get("/offices", params={"name": "RIVENMOOR"}, headers=headers).json()
    assert [o["id"] for o in lower] == [o["id"] for o in upper]
    assert len(lower) >= 1


def test_offices_report_provenance_fields(client, seeded):
    resp = client.get("/offices", headers=auth_headers("staff@example.org"))
    row = resp.json()[0]
    assert "updated_at" in row and "verified_at" in row and "verified_by" in row
    # Nothing is verified until a human says so -- inventing a date from
    # updated_at would manufacture the confidence this feature removes.
    assert row["verified_at"] is None
    assert row["verified_by"] is None


def test_verify_stamps_time_and_person(client, seeded):
    headers = auth_headers("staff@example.org")
    office_id = client.get("/offices", headers=headers).json()[0]["id"]

    resp = client.post(f"/offices/{office_id}/verify", headers=headers)
    assert resp.status_code == 200
    body = resp.json()
    assert body["verified_at"] is not None
    assert body["verified_by"]

    # And it survives a re-read, not just the response of the write.
    again = client.get(f"/offices/{office_id}", headers=headers).json()
    assert again["verified_at"] == body["verified_at"]
    assert again["verified_by"] == body["verified_by"]


def test_any_role_can_verify(client, seeded):
    """Confirming existing data changes nothing, and the staff placing the calls
    are the ones who learn a number is still good."""
    office_id = client.get("/offices", headers=auth_headers("staff@example.org")).json()[0]["id"]
    resp = client.post(f"/offices/{office_id}/verify", headers=auth_headers("staff@example.org"))
    assert resp.status_code == 200


def test_verify_is_tenant_scoped(client, db_session, seeded):
    other_org = Organization(name="Other Org", slug="other-org-verify")
    db_session.add(other_org)
    db_session.flush()
    other_office = Office(org_id=other_org.id, provider_name="Other Org Clinic", specialty="Cardiology")
    db_session.add(other_office)
    db_session.commit()

    resp = client.post(f"/offices/{other_office.id}/verify", headers=auth_headers("staff@example.org"))
    assert resp.status_code == 404


def test_similar_route_is_not_shadowed_by_the_id_route(client, seeded):
    """/offices/similar must be declared before /offices/{office_id}; with the
    dynamic route first FastAPI parses "similar" as an id and 422s."""
    resp = client.get("/offices/similar", params={"name": "cardio"}, headers=auth_headers("staff@example.org"))
    assert resp.status_code == 200, resp.text


def test_similar_finds_substring_and_typo_matches(client, seeded):
    headers = auth_headers("staff@example.org")
    # "Dunholt Cardiology" and "Rivenmoor Cardio" both contain the probe.
    names = {o["provider_name"] for o in client.get(
        "/offices/similar", params={"name": "cardio"}, headers=headers).json()}
    assert "Dunholt Cardiology" in names

    # A transposition should still surface the original.
    typo = {o["provider_name"] for o in client.get(
        "/offices/similar", params={"name": "Dunhlot Cardiology"}, headers=headers).json()}
    assert "Dunholt Cardiology" in typo


def test_similar_ignores_short_probes_and_other_orgs(client, db_session, seeded):
    headers = auth_headers("staff@example.org")
    assert client.get("/offices/similar", params={"name": "ca"}, headers=headers).json() == []

    other = Organization(name="Other", slug="other-org-similar")
    db_session.add(other)
    db_session.flush()
    db_session.add(Office(org_id=other.id, provider_name="Dunholt Cardiology", specialty="Cardiology"))
    db_session.commit()

    ids = [o["id"] for o in client.get("/offices/similar", params={"name": "Dunholt Cardiology"}, headers=headers).json()]
    assert all(i in {seeded["offices"]["cardio_pdvc"].id, seeded["offices"]["cardio_cranston"].id} for i in ids)


def test_similar_rejects_an_unbounded_probe(client, seeded):
    """SequenceMatcher over every office is O(probe x candidate); an unbounded
    probe is a CPU denial of service from any authenticated account."""
    resp = client.get("/offices/similar", params={"name": "a" * 5000},
                      headers=auth_headers("staff@example.org"))
    assert resp.status_code == 422


def test_name_filter_rejects_an_unbounded_probe(client, seeded):
    resp = client.get("/offices", params={"name": "a" * 5000},
                      headers=auth_headers("staff@example.org"))
    assert resp.status_code == 422


# --- an office with no status row for a plan has never been asked about it ----

def test_office_with_no_row_for_a_plan_counts_as_unknown(client, seeded, db_session):
    """`show_unknown` has to include offices with no row at all for the plan.

    "Unknown" means nobody has checked, and an office nobody has entered against
    a plan is the purest case of that. The filter was a bare EXISTS over
    office_insurance_status, which is false when there is no row -- so those
    offices matched nothing, including for users who had explicitly ticked the
    box promising to include them. Offices with no row are common, because the
    status matrix is sparse; dropping them hides a large share of the
    directory from every insurance filter.
    """
    # o2 has a NFP Medicaid row but none for Ashcombe Health at all.
    o2 = seeded["offices"]["cardio_cranston"]
    names = lambda r: {o["provider_name"] for o in r.json()}

    with_unknown = client.get(
        "/offices?insurances=Ashcombe Health&show_unknown=true", headers=auth_headers("staff@example.org"))
    assert with_unknown.status_code == 200
    assert o2.provider_name in names(with_unknown), \
        "an office with no Ashcombe Health row should match when unknown is included"

    without = client.get(
        "/offices?insurances=Ashcombe Health&show_unknown=false", headers=auth_headers("staff@example.org"))
    assert o2.provider_name not in names(without), \
        "with unknown excluded, only an explicit 'accepted' should match"
    # o1 is explicitly accepted for Ashcombe Health, so it survives either way.
    assert seeded["offices"]["cardio_pdvc"].provider_name in names(without)


def test_explicit_unknown_and_absent_row_behave_identically(client, seeded, db_session):
    """The two representations of "not checked" must not diverge."""
    from app.models import OfficeInsuranceStatus, Status
    o1 = seeded["offices"]["cardio_pdvc"]
    # Make o1's Ashcombe Health row an explicit unknown; o2 has no Ashcombe Health row at all.
    db_session.query(OfficeInsuranceStatus).filter_by(
        office_id=o1.id, plan_id=seeded["plans"]["Ashcombe Health"].id
    ).update({"status": Status.unknown})
    db_session.commit()

    r = client.get("/offices?insurances=Ashcombe Health&show_unknown=true",
                   headers=auth_headers("staff@example.org"))
    found = {o["provider_name"] for o in r.json()}
    assert o1.provider_name in found and seeded["offices"]["cardio_cranston"].provider_name in found


# ----------------------------------------------------------- search_field ---
# The search box can point at phone, fax or public notes as well as the name,
# so someone can find a record they remember by its number rather than by what
# it is called.


def _searchable_office(db_session, seeded, **kwargs):
    o = Office(org_id=seeded["org"].id, specialty="Cardiology", **kwargs)
    db_session.add(o)
    db_session.commit()
    return o


def test_search_field_targets_phone_fax_and_notes(client, db_session, seeded):
    _searchable_office(
        db_session, seeded,
        provider_name="Brindlecove Clinic",
        phone="(262) 555-0199", fax="(262) 555-0182",
        notes="Ask for Marta at the front desk.",
    )
    headers = auth_headers("staff@example.org")

    def names(**params):
        return {o["provider_name"] for o in client.get("/offices", params=params, headers=headers).json()}

    assert names(name="5550199", search_field="phone") == {"Brindlecove Clinic"}
    assert names(name="5550182", search_field="fax") == {"Brindlecove Clinic"}
    assert names(name="Marta", search_field="notes") == {"Brindlecove Clinic"}

    # Each field searches only itself: the fax number must not answer a phone
    # search, or the selector would be decorative.
    assert names(name="5550182", search_field="phone") == set()
    assert names(name="Marta", search_field="phone") == set()


def test_phone_search_ignores_formatting_on_both_sides(client, db_session, seeded):
    """Nobody remembers which of the three formats a record was entered in."""
    _searchable_office(db_session, seeded, provider_name="Formatted", phone="(262) 555-0123")
    _searchable_office(db_session, seeded, provider_name="Plain", phone="2625550124")
    headers = auth_headers("staff@example.org")

    def names(term):
        return {o["provider_name"] for o in
                client.get("/offices", params={"name": term, "search_field": "phone"}, headers=headers).json()}

    for term in ("2625550123", "(262) 555-0123", "262-555-0123", "262.555.0123"):
        assert names(term) == {"Formatted"}, f"{term!r} should find the formatted record"
    for term in ("2625550124", "262-555-0124"):
        assert names(term) == {"Plain"}, f"{term!r} should find the unformatted record"


def test_search_field_defaults_to_name_and_rejects_unknown_columns(client, db_session, seeded):
    _searchable_office(db_session, seeded, provider_name="Brindlecove Clinic", phone="(262) 555-0199")
    headers = auth_headers("staff@example.org")

    def names(**params):
        return {o["provider_name"] for o in client.get("/offices", params=params, headers=headers).json()}

    # Omitted entirely -- the behavior every existing caller depends on.
    assert names(name="Brindlecove") == {"Brindlecove Clinic"}
    # An unknown column must not fall back to the name search: a scanner's path
    # traversal rule would see a path segment sent as search_field answer
    # exactly like the original and flag it. The five values the app sends are
    # the whole allow-list; anything else is
    # refused before the query builder (whose own fallback stays as a second line).
    for bad in ("region", "id; drop table offices", "", "offices", "../../etc/passwd"):
        for path in ("/offices", "/offices/groups", "/directory/search", "/directory/layer-matches"):
            resp = client.get(path, params={"name": "Brindlecove", "search_field": bad}, headers=headers)
            assert resp.status_code == 422, (path, bad, resp.status_code)


@pytest.mark.parametrize("field", ["provider_name", "phone", "fax", "notes", "person"])
@pytest.mark.parametrize("path", ["/offices", "/offices/groups", "/directory/search", "/directory/layer-matches"])
def test_every_allowed_search_field_still_answers(client, db_session, seeded, field, path):
    _searchable_office(db_session, seeded, provider_name="Brindlecove Clinic", phone="(262) 555-0199")
    resp = client.get(path, params={"name": "Brindlecove", "search_field": field},
                      headers=auth_headers("staff@example.org"))
    assert resp.status_code == 200, resp.text


def test_numeric_search_with_no_digits_left_is_not_a_match_all(client, db_session, seeded):
    """A term that is nothing but separators strips to empty. It must not turn
    into an unfiltered list -- an empty search is not "every office"."""
    _searchable_office(db_session, seeded, provider_name="Brindlecove Clinic", phone="(262) 555-0199")
    headers = auth_headers("staff@example.org")
    rows = client.get("/offices", params={"name": "()- .", "search_field": "phone"}, headers=headers).json()
    assert rows == []


# --- no explicit null reaches a NOT NULL office column, on any route -------
# change_requests.py's submit/remap/approve share
# `phi_guard.NOT_NULLABLE_OFFICE_FIELDS` and are covered in
# tests/test_change_requests.py; these are the direct-edit routes
# (`update_office` checks for nulls, and `create_office` does not rely on
# `website`'s column default to rescue an explicit `None`, which it never
# does on an UPDATE).

@pytest.mark.parametrize("field", ["provider_name", "website"])
def test_patch_office_rejects_null_for_a_not_null_field(client, seeded, field):
    office_id = seeded["offices"]["cardio_pdvc"].id
    resp = client.patch(
        f"/offices/{office_id}", json={field: None}, headers=auth_headers("steward@example.org"),
    )
    assert resp.status_code == 400, resp.text
    assert resp.json()["detail"] == f"{field} cannot be empty"

    # The office is untouched, and the directory keeps serving it -- the
    # whole point of refusing before `setattr`, not after.
    listing = client.get("/offices", headers=auth_headers("staff@example.org"))
    assert listing.status_code == 200
    one = client.get(f"/offices/{office_id}", headers=auth_headers("staff@example.org"))
    assert one.status_code == 200


def test_patch_office_null_is_not_committed(client, seeded, db_session):
    """Control: the refusal has to happen before the flush, not just
    before the response -- a fresh session must never see the null either."""
    from sqlalchemy.orm import Session as _Session

    office_id = seeded["offices"]["cardio_pdvc"].id
    before = db_session.get(Office, office_id).website
    resp = client.patch(
        f"/offices/{office_id}", json={"website": None}, headers=auth_headers("steward@example.org"),
    )
    assert resp.status_code == 400
    with _Session(bind=db_session.get_bind()) as fresh:
        stored = fresh.get(Office, office_id).website
    assert stored == before  # unchanged, never nulled


def test_create_office_rejects_null_website(client, seeded):
    resp = client.post(
        "/offices",
        json={"provider_name": "Synthetic Null Office", "website": None},
        headers=auth_headers("steward@example.org"),
    )
    assert resp.status_code == 400, resp.text
    assert resp.json()["detail"] == "website cannot be empty"
    listing = client.get("/offices", headers=auth_headers("staff@example.org"))
    assert listing.status_code == 200


def test_create_office_rejects_null_provider_name(client, seeded):
    """`OfficeCreate.provider_name` is a required `str`, so pydantic itself
    refuses a null here with its own 422 before the route ever runs -- never
    a 500, and never a stored row. A schema-level pydantic refusal may stay
    422 provided the body echoes no submitted value, so this pins the exact
    code, not "400 or 422" -- and pins that the body carries no `input`
    either, the thing that makes 422 safe to leave alone here."""
    resp = client.post(
        "/offices",
        json={"provider_name": None},
        headers=auth_headers("steward@example.org"),
    )
    assert resp.status_code == 422, resp.text
    for err in resp.json()["detail"]:
        assert "input" not in err
    listing = client.get("/offices", headers=auth_headers("staff@example.org"))
    assert listing.status_code == 200


def test_create_office_still_accepts_a_null_for_a_nullable_field(client, seeded):
    """`notes`/`specialty` are nullable TEXT columns
    (`phi_guard.NULLABLE_TEXT_OFFICE_FIELDS`): an explicit null is resolved
    to `""` by `phi_guard.normalize_office_nulls` before `Office(**fields)`
    is ever constructed, not left as a literal database NULL for the
    column default to (not) rescue -- see the parametrized tests below."""
    resp = client.post(
        "/offices",
        json={"provider_name": "Synthetic Null Notes Office", "notes": None, "specialty": None},
        headers=auth_headers("steward@example.org"),
    )
    assert resp.status_code == 201, resp.text
    assert resp.json()["notes"] == ""
    assert resp.json()["specialty"] == ""


# --- no explicit null in ANY office field 500s anything -----------------
# `_reject_null_office_fields` checks the three NOT NULL columns, and a null
# for any of the other eleven (`notes`, `specialty`, `new_patients`, ...) must
# not be stored as a literal database NULL, which would 500
# `serialize_office`/`OfficeOut` for the whole listing it appeared in -- not
# just the one row. `phi_guard.normalize_office_nulls`, called from
# `_reject_null_office_fields` (this file), `change_requests.py`'s submit,
# remap and approval backstop (see test_change_requests.py) and nowhere
# else, is the one place that logic lives.

from app.phi_guard import NULLABLE_NON_TEXT_OFFICE_FIELDS, NULLABLE_TEXT_OFFICE_FIELDS  # noqa: E402


@pytest.mark.parametrize("field", sorted(NULLABLE_TEXT_OFFICE_FIELDS))
def test_patch_office_clears_a_nullable_text_field(client, seeded, field):
    """An explicit null for any nullable TEXT office column means "clear
    it": stored (and served back) as "", never a database NULL."""
    office_id = seeded["offices"]["cardio_pdvc"].id
    resp = client.patch(
        f"/offices/{office_id}", json={field: None}, headers=auth_headers("steward@example.org"),
    )
    assert resp.status_code == 200, resp.text
    assert resp.json()[field] == ""

    one = client.get(f"/offices/{office_id}", headers=auth_headers("staff@example.org"))
    assert one.status_code == 200, one.text
    assert one.json()[field] == ""
    listing = client.get("/offices", headers=auth_headers("staff@example.org"))
    assert listing.status_code == 200


@pytest.mark.parametrize("field", sorted(NULLABLE_NON_TEXT_OFFICE_FIELDS))
def test_patch_office_rejects_null_for_a_status_field(client, seeded, field):
    """A Status enum column has no empty value of its own (`unknown` is a
    real, distinct Status a caller can send on purpose) -- an explicit null
    is refused with a 400 naming only the key, the same as a NOT NULL
    column, and the directory keeps serving the office untouched."""
    office_id = seeded["offices"]["cardio_pdvc"].id
    resp = client.patch(
        f"/offices/{office_id}", json={field: None}, headers=auth_headers("steward@example.org"),
    )
    assert resp.status_code == 400, resp.text
    assert resp.json()["detail"] == f"{field} cannot be empty"
    one = client.get(f"/offices/{office_id}", headers=auth_headers("staff@example.org"))
    assert one.status_code == 200


@pytest.mark.parametrize("field", sorted(NULLABLE_TEXT_OFFICE_FIELDS))
def test_create_office_clears_a_nullable_text_field(client, seeded, field):
    resp = client.post(
        "/offices",
        json={"provider_name": f"Synthetic Null {field} Create Office", field: None},
        headers=auth_headers("steward@example.org"),
    )
    assert resp.status_code == 201, resp.text
    assert resp.json()[field] == ""
    listing = client.get("/offices", headers=auth_headers("staff@example.org"))
    assert listing.status_code == 200


@pytest.mark.parametrize("field", sorted(NULLABLE_NON_TEXT_OFFICE_FIELDS))
def test_create_office_rejects_null_for_a_status_field(client, seeded, field):
    resp = client.post(
        "/offices",
        json={"provider_name": f"Synthetic Null {field} Create Office 2", field: None},
        headers=auth_headers("steward@example.org"),
    )
    assert resp.status_code == 400, resp.text
    assert resp.json()["detail"] == f"{field} cannot be empty"


# --- the record page's street ----------------------


def test_the_office_record_carries_its_address_line(client, db_session, seeded):
    office = seeded["offices"]["cardio_pdvc"]
    office.address_line = "100 Example Street, Suite 2"
    db_session.commit()
    body = client.get(f"/offices/{office.id}", headers=auth_headers("lite@example.org")).json()
    assert body["address_line"] == "100 Example Street, Suite 2"


@pytest.mark.parametrize("stored", ("", "   "))
def test_no_street_is_null(client, db_session, seeded, stored):
    office = seeded["offices"]["cardio_cranston"]
    office.address_line = stored
    db_session.commit()
    body = client.get(f"/offices/{office.id}", headers=auth_headers("staff@example.org")).json()
    assert "address_line" in body and body["address_line"] is None


def test_only_the_record_read_gains_the_street(client, db_session, seeded):
    office = seeded["offices"]["cardio_pdvc"]
    office.address_line = "100 Example Street"
    db_session.commit()
    rows = client.get("/offices", headers=auth_headers("staff@example.org")).json()
    assert rows and all("address_line" not in r for r in rows)
    verified = client.post(f"/offices/{office.id}/verify", headers=auth_headers("staff@example.org")).json()
    assert "address_line" not in verified
