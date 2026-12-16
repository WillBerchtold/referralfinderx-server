"""GET /offices/groups -- the directory folded to one row per practice.

The shapes seeded here are modeled on real directory shapes, because the
cases that matter are the ones a live directory contains: a
chain whose 20 sites disagree on every status column, a practice filed under two
specialties, two sites in one town, and offices with no location recorded.
"""
from datetime import datetime, timezone

import pytest

from app.models import Office, OfficeInsuranceStatus, Organization, Status

from .conftest import auth_headers

STAFF = auth_headers("staff@example.org")


def _get(client, headers=STAFF, **params):
    resp = client.get("/offices/groups", params=params, headers=headers)
    assert resp.status_code == 200, resp.text
    return resp


def _by_name(resp) -> dict:
    return {g["provider_name"]: g for g in resp.json()}


@pytest.fixture()
def practices(db_session, seeded):
    """Multi-site practices added to the seeded org.

    Returns the office rows by name, since several cases turn on an office
    having no insurance row at all rather than an explicit unknown.
    """
    org = seeded["org"]
    ashcombe = seeded["plans"]["Ashcombe Health"]
    made: dict[str, list[Office]] = {}

    def office(name, **kw):
        kw.setdefault("specialty", "PT/OT")
        kw.setdefault("region", "Waukesha County")
        o = Office(org_id=org.id, provider_name=name, **kw)
        db_session.add(o)
        made.setdefault(name, []).append(o)
        return o

    # The chain: 20 sites, two of them in Mukwonago, spanning six regions, and
    # disagreeing on all three status columns. The worst case in the directory.
    towns = [
        ("New Berlin", "Waukesha County"), ("Brookfield", "Waukesha County"),
        ("Menomonee Falls", "Waukesha County"), ("Madras, OR", "Oregon"),
        ("Portland, OR", "Oregon"), ("Eugene, OR", "Oregon"),
        ("Oconomowoc", "Waukesha County"), ("Twin Lakes", "Kenosha County"),
        ("Elkhart Lake", "Sheboygan County"), ("Mukwonago", "Waukesha County"),
        ("Mukwonago", "Waukesha County"), ("Union Grove", "Racine County"),
        ("Cedar Grove", "Sheboygan County"), ("Somers", "Kenosha County"),
        ("Salem Lakes", "Kenosha County"), ("Delafield", "Waukesha County"),
        ("Paddock Lake", "Kenosha County"), ("Waukesha", "Waukesha County"),
        ("Caledonia", "Racine County"), ("Fort Atkinson", "Jefferson County"),
    ]
    for i, (town, region) in enumerate(towns):
        office(
            "Orrisvale Physical Therapy", location=town, region=region,
            phone="262-555-%04d" % (1000 + i),
            new_patients=Status.accepted if i else Status.declined,
            pedi=Status.accepted if i % 3 else Status.declined,
            spanish=Status.accepted if i % 2 else Status.declined,
        )

    # The two-specialty practice: one name, two specialties. Collapses to one row naming both.
    for town in ("Caledonia", "Trevor", "Waukesha", "Union Grove", "Sheboygan"):
        office("Ortho WI", specialty="Ortho", location=town)
    for town in ("Caledonia", "Trevor", "Waukesha"):
        office("Ortho WI", specialty="Podiatry", location=town)

    # Agrees on everything, so nothing may be reported as varying.
    for town in ("Wind Point", "Muskego", "Sussex"):
        office("Kestrow Dermatology", specialty="Dermatology", location=town,
               phone="262-555-0157", new_patients=Status.accepted,
               pedi=Status.accepted, spanish=Status.accepted)

    # Two sites, neither with a location recorded.
    office("Dr. Ilse Marrowby", specialty="Cardiology", location="", region="")
    office("Dr. Ilse Marrowby", specialty="Cardiology", location="", region="")

    db_session.flush()

    # Two of the three accept Ashcombe Health and the third has no row at all. An absent
    # row is unknown, exactly as the filter treats it, so the group varies.
    for o in made["Kestrow Dermatology"][:2]:
        db_session.add(
            OfficeInsuranceStatus(office_id=o.id, plan_id=ashcombe.id, status=Status.accepted)
        )
    for o in made["Ortho WI"]:
        db_session.add(
            OfficeInsuranceStatus(office_id=o.id, plan_id=ashcombe.id, status=Status.accepted)
        )

    db_session.commit()
    return made


# --- The contract -----------------------------------------------------------

def test_requires_auth(client):
    assert client.get("/offices/groups").status_code == 401


@pytest.mark.parametrize("email", [
    "lite@example.org", "staff@example.org", "steward@example.org", "owner@example.org",
])
def test_every_access_level_can_group(client, practices, email):
    """Grouping is a way of reading the directory, not a capability."""
    _get(client, headers=auth_headers(email))


def test_a_twenty_site_chain_collapses_to_one_row(client, practices):
    groups = _by_name(_get(client, name="Orrisvale"))
    assert set(groups) == {"Orrisvale Physical Therapy"}
    g = groups["Orrisvale Physical Therapy"]
    assert g["kind"] == "group"
    assert g["site_count"] == 20
    assert len(g["sites"]) == 20
    # Two sites share Mukwonago, so the town list is shorter than the count.
    assert len(g["towns"]) == 19
    assert g["regions"] == [
        "Jefferson County", "Kenosha County", "Oregon",
        "Racine County", "Sheboygan County", "Waukesha County",
    ]


def test_counts_are_groups_and_sites(client, practices):
    resp = _get(client)
    assert int(resp.headers["X-Total-Count"]) == len(resp.json())
    sites = sum(g["site_count"] for g in resp.json())
    assert int(resp.headers["X-Total-Site-Count"]) == sites
    assert len(resp.json()) < sites


def test_one_name_two_specialties_is_one_row(client, practices):
    """The load-bearing case for grouping on the name alone."""
    g = _by_name(_get(client, name="Ortho WI"))["Ortho WI"]
    assert g["site_count"] == 8
    assert g["specialties"] == ["Ortho", "Podiatry"]


def test_specialty_filter_narrows_the_row_it_describes(client, practices):
    """A group only ever holds matching sites, so its cells describe those."""
    g = _by_name(_get(client, name="Ortho WI", specialty="Ortho"))["Ortho WI"]
    assert g["specialties"] == ["Ortho"]
    assert g["site_count"] == 5
    assert {s["specialty"] for s in g["sites"]} == {"Ortho"}


def test_divergent_sites_report_varies(client, practices):
    g = _by_name(_get(client, name="Orrisvale"))["Orrisvale Physical Therapy"]
    assert g["new_patients"] == "varies"
    assert g["pedi"] == "varies"
    assert g["spanish"] == "varies"
    assert g["phone"] == ""
    assert set(g["varies"]) >= {"new_patients", "pedi", "spanish", "phone"}


def test_agreeing_sites_report_the_shared_value(client, practices):
    g = _by_name(_get(client, name="Kestrow"))["Kestrow Dermatology"]
    assert g["new_patients"] == "accepted"
    assert g["pedi"] == "accepted"
    assert g["spanish"] == "accepted"
    assert g["phone"] == "262-555-0157"
    assert "phone" not in g["varies"]


def test_accepted_plus_unknown_is_varies_never_accepted(client, practices, db_session):
    """The rule that keeps a coordinator from calling the one site that cannot help."""
    sites = practices["Kestrow Dermatology"]
    sites[1].new_patients = Status.unknown
    db_session.commit()

    assert _by_name(_get(client, name="Kestrow"))["Kestrow Dermatology"]["new_patients"] == "varies"


def test_singleton_group_matches_its_office(client, seeded):
    g = _by_name(_get(client, name="Dunholt Cardiology"))["Dunholt Cardiology"]
    office = g["sites"][0]
    assert g["site_count"] == 1
    assert g["varies"] == []
    assert g["pedi"] == office["pedi"]
    assert g["phone"] == office["phone"]
    assert g["towns"] == [office["location"]]


def test_insurance_rolls_up_agree_conflict_and_absent(client, practices):
    groups = _by_name(_get(client))
    # All eight sites accept Ashcombe Health.
    assert groups["Ortho WI"]["insurance"]["Ashcombe Health"] == "accepted"
    # Two accept it and the third has no row at all, which is unknown.
    assert groups["Kestrow Dermatology"]["insurance"]["Ashcombe Health"] == "varies"
    assert "insurance:Ashcombe Health" in groups["Kestrow Dermatology"]["varies"]
    # A plan no site was ever asked about is unknown, not missing.
    assert groups["Orrisvale Physical Therapy"]["insurance"]["NFP Medicaid"] == "unknown"


def test_group_matches_when_any_site_matches(client, practices, db_session):
    """And the row then describes only the sites that matched."""
    sites = practices["Orrisvale Physical Therapy"]
    for o in sites:
        o.spanish = Status.declined
    sites[0].spanish = Status.accepted
    db_session.commit()

    g = _by_name(_get(client, spanish="true"))["Orrisvale Physical Therapy"]
    assert g["site_count"] == 1
    assert [s["id"] for s in g["sites"]] == [sites[0].id]
    assert g["spanish"] == "accepted"


def test_blank_locations_are_dropped_not_rendered_empty(client, practices):
    g = _by_name(_get(client, name="Marrowby"))["Dr. Ilse Marrowby"]
    assert g["site_count"] == 2
    assert g["towns"] == []
    assert g["regions"] == []


def test_closed_sites_are_excluded_by_default(client, practices, db_session):
    practices["Kestrow Dermatology"][0].is_closed = True
    db_session.commit()

    assert _by_name(_get(client, name="Kestrow"))["Kestrow Dermatology"]["site_count"] == 2
    g = _by_name(_get(client, name="Kestrow", include_closed="true"))["Kestrow Dermatology"]
    assert g["site_count"] == 3
    assert g["closed_count"] == 1


def test_verified_at_is_the_oldest_and_none_when_any_site_never_was(client, practices, db_session):
    sites = practices["Kestrow Dermatology"]
    older = datetime(2026, 1, 1, tzinfo=timezone.utc)
    newer = datetime(2026, 6, 1, tzinfo=timezone.utc)
    sites[0].verified_at = older
    sites[1].verified_at = newer
    db_session.commit()

    # One site has never been verified, so the practice has not been.
    assert _by_name(_get(client, name="Kestrow"))["Kestrow Dermatology"]["verified_at"] is None

    sites[2].verified_at = newer
    db_session.commit()
    stamp = _by_name(_get(client, name="Kestrow"))["Kestrow Dermatology"]["verified_at"]
    assert stamp.startswith("2026-01-01")


# --- Paging and sorting -----------------------------------------------------

def test_paging_partitions_the_groups(client, practices):
    everything = [g["provider_name"] for g in _get(client).json()]
    assert len(everything) >= 4

    seen = []
    for offset in range(0, len(everything), 2):
        seen += [g["provider_name"] for g in _get(client, limit=2, offset=offset).json()]
    assert seen == everything, "paging repeated or skipped a group"


def test_limit_counts_groups_not_offices(client, practices):
    resp = _get(client, limit=1)
    assert len(resp.json()) == 1
    assert int(resp.headers["X-Total-Count"]) > 1
    # The one group carries more offices than the limit, which counts groups.
    assert int(resp.headers["X-Total-Site-Count"]) > 1


def test_ungroupable_sort_falls_back_rather_than_failing(client, practices):
    """subspecialty has no meaning across a group, so it is not an error."""
    names = [g["provider_name"] for g in _get(client, sort="subspecialty").json()]
    assert names == sorted(names)


def test_status_sort_agrees_with_the_rendered_rollup(client, practices):
    """All-accepted sorts before varies, which sorts before none-accepted."""
    rows = _get(client, sort="new_patients", direction="asc").json()
    rank = {"accepted": 0, "varies": 1}
    seen = [rank.get(g["new_patients"], 2) for g in rows]
    assert seen == sorted(seen), [(g["provider_name"], g["new_patients"]) for g in rows]


# --- The two paths cannot drift ---------------------------------------------

@pytest.mark.parametrize("params", [
    {},
    {"specialty": "PT/OT"},
    {"specialty": "Ortho"},
    {"insurances": "Ashcombe Health"},
    {"locations": "Kenosha County"},
    {"spanish": "true"},
    {"include_closed": "true"},
    {"name": "Ortho"},
])
def test_grouped_and_ungrouped_return_the_same_offices(client, practices, params):
    """The claim the whole design rests on.

    If these ever differ, a group is asserting something about a site the
    directory itself would not have returned -- the one defect a grouped view
    can have that nobody looking at it can see.
    """
    flat = client.get("/offices", params=params, headers=STAFF)
    assert flat.status_code == 200, flat.text
    expected = {o["id"] for o in flat.json()}

    grouped = _get(client, **params)
    actual = {s["id"] for g in grouped.json() for s in g["sites"]}

    assert actual == expected
    assert sum(g["site_count"] for g in grouped.json()) == len(expected)


def test_a_group_never_holds_another_tenants_office(client, db_session, seeded):
    other = Organization(name="Second", slug="second")
    db_session.add(other)
    db_session.flush()
    db_session.add(Office(org_id=other.id, provider_name="Dunholt Cardiology",
                          specialty="Cardiology", location="Elsewhere"))
    db_session.commit()

    g = _by_name(_get(client, name="Dunholt Cardiology"))["Dunholt Cardiology"]
    assert g["site_count"] == 1
    assert g["towns"] == ["Waukesha"]


# --- name_exact, which the bulk-edit path needs -----------------------------

def test_name_exact_is_a_lookup_not_a_search(client, practices):
    loose = client.get("/offices", params={"name": "Ortho"}, headers=STAFF)
    exact = client.get(
        "/offices", params={"name": "Ortho WI", "name_exact": "true"}, headers=STAFF
    )
    assert {o["provider_name"] for o in loose.json()} >= {"Ortho WI"}
    assert {o["provider_name"] for o in exact.json()} == {"Ortho WI"}

    # A substring of a real name matches nothing when the lookup is exact.
    none = client.get("/offices", params={"name": "Ortho", "name_exact": "true"}, headers=STAFF)
    assert none.json() == []


# --- Cost -------------------------------------------------------------------

def test_grouping_does_not_cost_a_query_per_office(client, practices, db_session, seeded):
    """A grouped page must not issue more queries than an ungrouped one.

    A group carries its offices inline and serialize_office reads closure,
    verified_by and custom_values, so a loader missing here is not a missing
    field -- it is two extra round trips per office, and it made grouping a
    specialty slower than not grouping it. Counted rather than timed, because a
    timing threshold on a local SQLite file proves nothing about a pooled
    Postgres a network hop away.
    """
    from sqlalchemy import event
    from sqlalchemy.engine import Engine
    from app.models import OfficeClosure

    # Neither relationship can be trivially empty, or the lazy load this guards
    # against never fires and the test passes for the wrong reason.
    sites = practices["Orrisvale Physical Therapy"]
    sites[0].verified_at = datetime(2026, 1, 1, tzinfo=timezone.utc)
    sites[0].verified_by_id = seeded["users"]["staff"].id
    sites[1].is_closed = True
    db_session.add(OfficeClosure(office_id=sites[1].id, reason="moved"))
    db_session.commit()

    def queries(fn):
        seen = []

        def before(conn, cursor, statement, params, context, many):
            seen.append(statement)

        # Every request gets a fresh session in production; this one seeded the
        # rows, so without expiring, its identity map answers the relationship
        # reads and no query is issued at all.
        db_session.expire_all()
        event.listen(Engine, "before_cursor_execute", before)
        try:
            fn()
        finally:
            event.remove(Engine, "before_cursor_execute", before)
        return seen

    params = {"specialty": "PT/OT", "include_closed": "true"}
    offices = len(client.get("/offices", params=params, headers=STAFF).json())
    assert offices >= 20, "the fixture has to be big enough for an N+1 to show"

    # The property that matters is not a number, it is that the number does not
    # move with the size of the result. One group's worth of offices and every
    # group's worth have to cost the same, or something is loading per office.
    one_group = queries(lambda: client.get(
        "/offices/groups", params={**params, "limit": 1}, headers=STAFF))
    every_group = queries(lambda: client.get(
        "/offices/groups", params=params, headers=STAFF))

    assert len(every_group) == len(one_group), (
        f"{len(one_group)} queries for one group, {len(every_group)} for all of them "
        f"({offices} offices). Something in list_office_groups loads per office -- "
        "check the loaders on the members query against what serialize_office reads."
    )

    # And it stays close to the ungrouped page, which does the same work without
    # the fold: grouped adds a second count (sites as well as groups) and one
    # read of the plan catalog.
    flat = queries(lambda: client.get("/offices", params=params, headers=STAFF))
    assert len(every_group) <= len(flat) + 3, (
        f"{len(every_group)} queries against {len(flat)} ungrouped."
    )


# --- What "all locations" means under a filter -------------------------------

def test_name_exact_composes_with_the_other_filters(client, practices):
    """The lookup behind "Edit all N", and the rule it has to obey.

    The two-specialty practice has eight sites, six filed under Ortho and two under Podiatry.
    Reached from a search for Ortho, the editor must offer the six the search
    returned. Offering all eight would rewrite two records the user never saw,
    and the count on the button would disagree with the row it was opened from.
    """
    unfiltered = client.get(
        "/offices",
        params={"name": "Ortho WI", "name_exact": "true", "include_closed": "true"},
        headers=STAFF,
    )
    assert {o["provider_name"] for o in unfiltered.json()} == {"Ortho WI"}
    assert len(unfiltered.json()) == 8

    scoped = client.get(
        "/offices",
        params={
            "name": "Ortho WI", "name_exact": "true", "include_closed": "true",
            "specialty": "Ortho",
        },
        headers=STAFF,
    )
    rows = scoped.json()
    assert len(rows) == 5
    assert {o["specialty"] for o in rows} == {"Ortho"}

    # And the number matches what the grouped row showed, so the button on the
    # record cannot contradict the row it was opened from.
    group = _by_name(_get(client, name="Ortho WI", specialty="Ortho"))["Ortho WI"]
    assert group["site_count"] == len(rows)
    assert {s["id"] for s in group["sites"]} == {o["id"] for o in rows}
