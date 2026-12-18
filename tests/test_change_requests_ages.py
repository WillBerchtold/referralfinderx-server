"""Ages through direct edits, change requests and history.
Every name is synthetic."""
import pytest

from app import touch
from app.models import (
    AgeRange,
    ChangeRequest,
    Office,
    Organization,
    Role,
    Status,
    UsageEvent,
    User,
)

from ._age_helpers import (
    STAFF,
    STEWARD,
    code,
    office,
    rng,
    tag,
)
from .conftest import auth_headers

PEDI_FROZEN = "The Pedi mark is no longer edited. Set the ages seen instead."
CLEAR_ONLY_EMPTY = "Clear all ages sends an empty list."
BOTH = ("age_ranges", "age_ranges_office_wide")


def _rows(db, o):
    db.expire_all()
    return sorted(
        (r.min_age_months, r.under_age_months, r.tag_id, r.origin)
        for r in db.query(AgeRange).filter(AgeRange.office_id == o.id)
    )


def _submit(client, payload, office_id=None, change_type="update", headers=STAFF, **extra):
    body = {"change_type": change_type, "payload": payload, **extra}
    if office_id is not None:
        body["office_id"] = office_id
    return client.post("/change-requests", json=body, headers=headers)


def _approve(client, cr_id, headers=STEWARD, **body):
    return client.post(f"/change-requests/{cr_id}/approve", json=body or None, headers=headers)


def _patch(client, o, body):
    return client.patch(f"/offices/{o.id}", json=body, headers=STEWARD)


# ---------------------------------------------------------------------------
# Bad payloads: 400 in plain words, never 422 or 500
# ---------------------------------------------------------------------------

BAD_ITEMS = [
    [{"min_age_months": "5", "under_age_months": None}],
    [{"min_age_months": 5.5, "under_age_months": None}],
    [{"min_age_months": -12, "under_age_months": None}],
    [{"min_age_months": None, "under_age_months": 216}],
    [{"under_age_months": 216}],
    ["0-216"],
    # The editor's save paths join ranges that touch or overlap, so five
    # touching ranges (one set once joined) and an overlapping pair are not
    # refusals here -- see test_editor_paths_join_what_used_to_be_refused
    # below. Five ranges that do not join are still more than 4.
    [{"min_age_months": 0, "under_age_months": 12}, {"min_age_months": 24, "under_age_months": 36},
     {"min_age_months": 48, "under_age_months": 60}, {"min_age_months": 72, "under_age_months": 84},
     {"min_age_months": 96, "under_age_months": None}],
    [{"min_age_months": 30, "under_age_months": None}],
    [{"min_age_months": 0, "under_age_months": 1440}],
]


@pytest.mark.parametrize("items", BAD_ITEMS)
def test_bad_payloads_are_400_everywhere(client, seeded, items):
    o = seeded["offices"]["cardio_pdvc"]
    for resp in (
        _submit(client, {"age_ranges": items}, o.id),
        client.patch(f"/offices/{o.id}", json={"age_ranges": items}, headers=STEWARD),
        client.post("/offices", json={"provider_name": "New Bad", "age_ranges": items}, headers=STEWARD),
    ):
        assert resp.status_code == 400, resp.text
        assert isinstance(resp.json()["detail"], str)


JOINED_ON_SAVE = [
    # Five touching ranges: one set, All ages, once joined.
    [{"min_age_months": 0, "under_age_months": 36}, {"min_age_months": 36, "under_age_months": 72},
     {"min_age_months": 72, "under_age_months": 144}, {"min_age_months": 144, "under_age_months": 216},
     {"min_age_months": 216, "under_age_months": None}],
    # An overlapping pair: Children under 18 and 10 and over.
    [{"min_age_months": 0, "under_age_months": 216}, {"min_age_months": 120, "under_age_months": None}],
]


@pytest.mark.parametrize("items", JOINED_ON_SAVE)
def test_editor_paths_join_what_used_to_be_refused(client, db_session, seeded, items):
    """The two lists that BAD_ITEMS used to refuse are joined on every editor
    save path -- a request, a direct edit, a new office -- into one All ages
    row."""
    requested, edited = seeded["offices"]["cardio_pdvc"], seeded["offices"]["cardio_cranston"]
    sub = _submit(client, {"age_ranges": items}, requested.id)
    assert sub.status_code in (200, 201), sub.text
    assert _approve(client, sub.json()["id"]).status_code == 200
    assert [(m, u, t) for m, u, t, _o in _rows(db_session, requested)] == [(0, None, None)]
    resp = client.patch(f"/offices/{edited.id}", json={"age_ranges": items}, headers=STEWARD)
    assert resp.status_code == 200, resp.text
    assert [(m, u, t) for m, u, t, _o in _rows(db_session, edited)] == [(0, None, None)]
    new = client.post("/offices", json={"provider_name": "New Joined", "age_ranges": items}, headers=STEWARD)
    assert new.status_code in (200, 201), new.text
    made = db_session.get(Office, new.json()["id"])
    assert [(m, u, t) for m, u, t, _o in _rows(db_session, made)] == [(0, None, None)]


def test_a_tag_from_another_org_is_refused(client, db_session, seeded):
    other = Organization(name="Synthetic Elsewhere", slug="synthetic-elsewhere")
    db_session.add(other)
    db_session.flush()
    foreign = tag(db_session, other, "Their Program")
    db_session.commit()
    o = seeded["offices"]["cardio_pdvc"]
    items = [{"min_age_months": 0, "under_age_months": 216, "tag_id": foreign.id}]
    assert _submit(client, {"age_ranges": items}, o.id).status_code == 400
    assert _patch(client, o, {"age_ranges": items}).status_code == 400


def test_the_write_path_uses_tag_id_never_a_program_name(client, db_session, seeded):
    """A program row is written by its `tag_id` alone. Two tags share a name
    here (different `tag_type`s, so the unique index allows it) -- a name match
    could not tell them apart -- and the item also carries a stale `program`
    name, exactly what `AgeRangeOut.program` round-trips as if a client echoed
    a read straight back. The write lands on the tag `tag_id` named, never the
    one `program` names."""
    org = seeded["org"]
    named_by_program = tag(db_session, org, "Ambiguous Program", tag_type="service")
    named_by_id = tag(db_session, org, "Ambiguous Program", tag_type="condition")
    o = office(db_session, org, "Prefers Tag Id")
    db_session.commit()
    items = [{"min_age_months": 36, "under_age_months": 216, "tag_id": named_by_id.id,
             "program": named_by_program.name}]
    r = _patch(client, o, {"age_ranges": items})
    assert r.status_code == 200, r.text
    db_session.expire_all()
    rows = db_session.query(AgeRange).filter(AgeRange.office_id == o.id).all()
    assert [(row.min_age_months, row.under_age_months, row.tag_id) for row in rows] == [
        (36, 216, named_by_id.id)]


def test_a_non_list_is_pydantics_422_on_the_direct_edit(client, seeded):
    o = seeded["offices"]["cardio_pdvc"]
    assert _patch(client, o, {"age_ranges": "Ages 5 and up"}).status_code == 422


@pytest.mark.parametrize("body", [
    {"age_ranges": [{"min_age_months": 0, "under_age_months": None}], "age_ranges_cleared": True},
    {"age_ranges_cleared": True},
    {"age_ranges": [], "age_ranges_cleared": "true"},
    {"age_ranges": [], "age_ranges_cleared": 1},
    {"age_ranges": [], "age_ranges_cleared": False},
])
def test_the_clear_flag_is_only_true_beside_an_empty_list(client, seeded, body):
    o = seeded["offices"]["cardio_pdvc"]
    r = _patch(client, o, body)
    assert r.status_code == 400
    assert r.json()["detail"] == CLEAR_ONLY_EMPTY
    r = _submit(client, body, o.id)
    assert r.status_code == 400
    assert r.json()["detail"] == CLEAR_ONLY_EMPTY


def test_the_flag_on_create_office_is_400(client, seeded):
    r = client.post("/offices", json={"provider_name": "Brand New", "age_ranges": [],
                                      "age_ranges_cleared": True}, headers=STEWARD)
    assert r.status_code == 400


def test_the_flag_on_an_add_office_request_is_400(client, seeded):
    r = _submit(client, {"provider_name": "Brand New", "age_ranges": [], "age_ranges_cleared": True},
                change_type="add_office")
    assert r.status_code == 400


# ---------------------------------------------------------------------------
# Never a plan, never a new value; remap refused
# ---------------------------------------------------------------------------

def test_age_keys_are_never_an_insurance_plan_or_a_new_value(client, db_session, seeded):
    o = seeded["offices"]["cardio_pdvc"]
    r = _submit(client, {"age_ranges": [{"min_age_months": 0, "under_age_months": 216}]}, o.id)
    assert r.status_code == 201, r.text
    assert r.json()["new_values"] == []
    r2 = _submit(client, {"age_ranges": [], "age_ranges_cleared": True}, o.id)
    assert r2.status_code == 201, r2.text
    assert r2.json()["new_values"] == []
    from app.routers.change_requests import RESERVED_PAYLOAD_KEYS
    assert {"age_ranges", "age_ranges_cleared"} <= RESERVED_PAYLOAD_KEYS


def test_remap_of_an_age_key_is_refused(client, seeded):
    o = seeded["offices"]["cardio_pdvc"]
    cr = _submit(client, {"age_ranges": [{"min_age_months": 0, "under_age_months": 216}]}, o.id).json()
    r = _approve(client, cr["id"], remap={"age_ranges": [{"min_age_months": 0, "under_age_months": None}]})
    assert r.status_code == 400
    r = _approve(client, cr["id"], remap={"age_ranges_cleared": True})
    assert r.status_code == 400
    assert client.get("/change-requests", headers=STEWARD).json()[0]["status"] == "Pending"


# ---------------------------------------------------------------------------
# _affected: the before/after and the change note
# ---------------------------------------------------------------------------

def test_affected_shows_before_after_and_the_change_note(client, db_session, seeded):
    o = office(db_session, seeded["org"], "Affected Office")
    rng(db_session, o, 0, 216)
    db_session.commit()
    _submit(client, {"age_ranges": [{"min_age_months": 0, "under_age_months": 264}]}, o.id)
    pending = client.get("/change-requests", headers=STEWARD).json()
    change = next(c for c in pending[0]["affected"][0]["changes"] if c["field"] == "age_ranges")
    assert change["before"] == "Children under 18"
    assert change["after"] == "Birth through 21 · Adds: Adults 18 through 21"


def test_affected_reads_not_recorded_and_clears(client, db_session, seeded):
    o = office(db_session, seeded["org"], "Blank Office", pedi=Status.accepted)
    db_session.commit()
    _submit(client, {"age_ranges": [], "age_ranges_cleared": True}, o.id)
    pending = client.get("/change-requests", headers=STEWARD).json()
    change = next(c for c in pending[0]["affected"][0]["changes"] if c["field"] == "age_ranges")
    assert change["before"] == "Not recorded"
    assert change["after"] == "Not recorded · Clears all ages. Ends the hint from the Pedi mark"


# ---------------------------------------------------------------------------
# proposed_ages: every target, plain formatted
# words, never the change note's "Adds:"/"Removes:" text
# ---------------------------------------------------------------------------

def test_proposed_ages_lists_every_target_not_only_the_ones_that_move(client, db_session, seeded):
    org = seeded["org"]
    changing = office(db_session, org, "Proposed Changing Office")
    rng(db_session, changing, 0, 216)
    unchanged = office(db_session, org, "Proposed Unchanged Office")
    rng(db_session, unchanged, 0, 264)
    db_session.commit()
    _submit(client, {"age_ranges": [{"min_age_months": 0, "under_age_months": 264}]},
            change_type="bulk_update", office_ids=[changing.id, unchanged.id])
    pending = client.get("/change-requests", headers=STEWARD).json()[0]
    rows = {r["office_id"]: r for r in pending["proposed_ages"]}
    # Both targets are listed, including the one the change would not move --
    # unlike `affected`, which only names offices a change actually moves.
    assert set(rows) == {changing.id, unchanged.id}
    assert rows[changing.id]["before"] == "Children under 18"
    assert rows[changing.id]["after"] == "Birth through 21"
    assert rows[changing.id]["provider_name"] == "Proposed Changing Office"
    assert rows[unchanged.id]["before"] == rows[unchanged.id]["after"] == "Birth through 21"
    # Never the change note's free text -- only `affected` carries that.
    for row in rows.values():
        assert "Adds" not in row["after"] and "Removes" not in row["after"]


def test_proposed_ages_reads_not_recorded_with_no_note(client, db_session, seeded):
    o = office(db_session, seeded["org"], "Proposed Blank Office", pedi=Status.accepted)
    db_session.commit()
    _submit(client, {"age_ranges": [], "age_ranges_cleared": True}, o.id)
    pending = client.get("/change-requests", headers=STEWARD).json()[0]
    row = pending["proposed_ages"][0]
    assert row == {"office_id": o.id, "provider_name": "Proposed Blank Office", "location": "",
                   "before": "Not recorded", "after": "Not recorded"}


def test_proposed_ages_for_add_office_has_no_office_id_yet(client, db_session, seeded):
    items = [{"min_age_months": 0, "under_age_months": 216}]
    _submit(client, {"provider_name": "Synthetic Proposed Add", "location": "Waukesha",
                     "age_ranges": items}, change_type="add_office")
    pending = client.get("/change-requests", headers=STEWARD).json()[0]
    assert pending["proposed_ages"] == [
        {"office_id": None, "provider_name": "Synthetic Proposed Add", "location": "Waukesha",
         "before": "", "after": "Children under 18"},
    ]


def test_proposed_ages_for_add_offices_lists_every_site(client, db_session, seeded):
    items = [{"min_age_months": 0, "under_age_months": 216}]
    _submit(client, {"provider_name": "Synthetic Proposed Chain", "age_ranges": items,
                     "locations": [{"location": "Waukesha", "region": "Waukesha County"},
                                   {"location": "New Berlin", "region": "Waukesha County"}]},
            change_type="add_offices")
    pending = client.get("/change-requests", headers=STEWARD).json()[0]
    rows = sorted(pending["proposed_ages"], key=lambda r: r["location"])
    assert rows == [
        {"office_id": None, "provider_name": "Synthetic Proposed Chain", "location": "New Berlin",
         "before": "", "after": "Children under 18"},
        {"office_id": None, "provider_name": "Synthetic Proposed Chain", "location": "Waukesha",
         "before": "", "after": "Children under 18"},
    ]


def test_proposed_ages_is_empty_without_an_age_key(client, db_session, seeded):
    o = seeded["offices"]["cardio_pdvc"]
    _submit(client, {"phone": "262-555-0100"}, o.id)
    pending = client.get("/change-requests", headers=STEWARD).json()[0]
    assert pending["proposed_ages"] == []


def test_proposed_ages_is_empty_once_decided(client, db_session, seeded):
    o = seeded["offices"]["cardio_pdvc"]
    cr = _submit(client, {"age_ranges": [{"min_age_months": 216, "under_age_months": None}]}, o.id).json()
    approved = _approve(client, cr["id"]).json()
    assert approved["status"] == "Approved"
    assert approved["proposed_ages"] == []


# ---------------------------------------------------------------------------
# Approval: sets, stamps and the marker
# ---------------------------------------------------------------------------

def test_approval_replaces_the_set_and_stamps(client, db_session, seeded):
    o = office(db_session, seeded["org"], "Approve Me")
    rng(db_session, o, 0, 216)
    db_session.commit()
    cr = _submit(client, {"age_ranges": [{"min_age_months": 0, "under_age_months": 264}]}, o.id).json()
    assert _approve(client, cr["id"]).status_code == 200
    assert _rows(db_session, o) == [(0, 264, None, "")]
    assert set(BOTH) <= set(o.touched_fields)


def test_program_only_changes_never_stamp_the_marker(client, db_session, seeded):
    org = seeded["org"]
    t1, t2 = tag(db_session, org, "Program One"), tag(db_session, org, "Program Two")
    o = office(db_session, org, "Programs Only")
    db_session.commit()
    for items in (
        [{"min_age_months": 216, "under_age_months": None, "tag_id": t1.id}],                   # add
        [{"min_age_months": 240, "under_age_months": None, "tag_id": t1.id}],                   # change
        [{"min_age_months": 240, "under_age_months": None, "tag_id": t1.id},
         {"min_age_months": 0, "under_age_months": 216, "tag_id": t2.id}],                      # add another
        [{"min_age_months": 0, "under_age_months": 216, "tag_id": t2.id}],                      # remove one
        [],                                                                                     # remove the last
    ):
        cr = _submit(client, {"age_ranges": items}, o.id).json()
        assert _approve(client, cr["id"]).status_code == 200
        db_session.refresh(o)
        assert "age_ranges_office_wide" not in o.touched_fields
    assert "age_ranges" in o.touched_fields


def test_empty_list_on_an_office_with_office_wide_rows_stamps_the_marker(client, db_session, seeded):
    o = office(db_session, seeded["org"], "Had Rows")
    rng(db_session, o, 216, None)
    db_session.commit()
    cr = _submit(client, {"age_ranges": []}, o.id).json()
    assert _approve(client, cr["id"]).status_code == 200
    db_session.refresh(o)
    assert "age_ranges_office_wide" in o.touched_fields
    assert _rows(db_session, o) == []


def test_the_flag_on_an_office_with_no_rows_stamps_and_leaves_a_trace(client, db_session, seeded):
    o = office(db_session, seeded["org"], "Clear Nothing", pedi=Status.declined)
    db_session.commit()
    r = _patch(client, o, {"age_ranges": [], "age_ranges_cleared": True})
    assert r.status_code == 200, r.text
    db_session.refresh(o)
    assert "age_ranges_office_wide" in o.touched_fields
    row = db_session.query(ChangeRequest).filter_by(office_id=o.id, change_type="direct_edit").one()
    assert row.payload == {"age_ranges": [], "age_ranges_cleared": True}
    ev = db_session.query(UsageEvent).filter_by(event_type="office.edited").all()
    assert any(o.id == e.details.get("office_id") and "age_ranges" in e.details.get("fields", []) for e in ev)


# ---------------------------------------------------------------------------
# A program-only edit keeps the seed
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("path", ["direct", "request"])
@pytest.mark.parametrize("kind, pedi, seeded_row", [
    ("ages_seeded_from_pedi", Status.accepted, (0, 228, "clinic_pedi_mark")),
    ("ages_from_notes", Status.unknown, (60, None, "clinic_notes")),
    ("ages_pedi_no_mark", Status.declined, None),
])
def test_a_program_only_edit_keeps_the_seed(client, db_session, seeded, path, kind, pedi, seeded_row):
    org = seeded["org"]
    iop = tag(db_session, org, "Adult IOP")
    o = office(db_session, org, f"Seed {kind} {path}", pedi=pedi,
               touched=BOTH if seeded_row else None)
    kept = None
    if seeded_row:
        kept = rng(db_session, o, seeded_row[0], seeded_row[1], origin=seeded_row[2])
    db_session.commit()
    created_at = kept.created_at if kept else None
    before_marker = dict(o.touched_fields).get("age_ranges_office_wide")

    items = ([{"min_age_months": seeded_row[0], "under_age_months": seeded_row[1]}] if seeded_row else [])
    items.append({"min_age_months": 216, "under_age_months": None, "tag_id": iop.id})
    if path == "direct":
        assert _patch(client, o, {"age_ranges": items}).status_code == 200
    else:
        cr = _submit(client, {"age_ranges": items}, o.id).json()
        assert _approve(client, cr["id"]).status_code == 200

    db_session.expire_all()
    rows = db_session.query(AgeRange).filter(AgeRange.office_id == o.id).all()
    untagged = [r for r in rows if r.tag_id is None]
    program = [r for r in rows if r.tag_id is not None]
    if seeded_row:
        assert len(untagged) == 1 and untagged[0].id == kept.id
        assert untagged[0].origin == seeded_row[2]
        assert untagged[0].created_at == created_at
    else:
        assert untagged == []
    assert [(r.min_age_months, r.origin) for r in program] == [(216, "")]
    o = db_session.get(Office, o.id)
    assert o.touched_fields.get("age_ranges_office_wide") == before_marker

    # Then a change of the untagged set rewrites it with origin ''.
    items2 = [{"min_age_months": 0, "under_age_months": 264},
              {"min_age_months": 216, "under_age_months": None, "tag_id": iop.id}]
    assert _patch(client, o, {"age_ranges": items2}).status_code == 200
    db_session.expire_all()
    rows = db_session.query(AgeRange).filter(AgeRange.office_id == o.id, AgeRange.tag_id.is_(None)).all()
    assert [(r.min_age_months, r.under_age_months, r.origin) for r in rows] == [(0, 264, "")]


def test_an_unchanged_resend_writes_nothing(client, db_session, seeded):
    org = seeded["org"]
    o = office(db_session, org, "Resend", pedi=Status.accepted, touched=BOTH)
    r0 = rng(db_session, o, 0, 228, origin="clinic_pedi_mark")
    db_session.commit()
    touched_before = dict(o.touched_fields)
    r = _patch(client, o, {"age_ranges": [{"min_age_months": 0, "under_age_months": 228}],
                           "pedi": "accepted"})
    assert r.status_code == 200, r.text
    db_session.expire_all()
    assert [x.id for x in db_session.query(AgeRange).filter_by(office_id=o.id)] == [r0.id]
    assert db_session.get(Office, o.id).touched_fields == touched_before
    assert db_session.query(ChangeRequest).filter_by(office_id=o.id, change_type="direct_edit").count() == 0


# ---------------------------------------------------------------------------
# Bulk, add office, add offices, idempotence, create
# ---------------------------------------------------------------------------

def test_bulk_update_applies_to_every_target(client, db_session, seeded):
    a, b = seeded["offices"]["cardio_pdvc"], seeded["offices"]["cardio_cranston"]
    cr = _submit(client, {"age_ranges": [{"min_age_months": 216, "under_age_months": None}]},
                 change_type="bulk_update", office_ids=[a.id, b.id]).json()
    assert _approve(client, cr["id"]).status_code == 200
    assert _rows(db_session, a) == _rows(db_session, b) == [(216, None, None, "")]


def test_add_office_and_add_offices_apply_to_every_new_site(client, db_session, seeded):
    items = [{"min_age_months": 0, "under_age_months": 216}]
    cr = _submit(client, {"provider_name": "Synthetic Kids Place", "age_ranges": items},
                 change_type="add_office").json()
    body = _approve(client, cr["id"]).json()
    new = db_session.get(Office, body["office_id"])
    assert _rows(db_session, new) == [(0, 216, None, "")]
    assert "age_ranges_office_wide" in new.touched_fields

    cr = _submit(client, {"provider_name": "Synthetic Kids Chain", "age_ranges": items,
                          "locations": [{"location": "Waukesha", "region": "Waukesha County"},
                                        {"location": "New Berlin", "region": "Waukesha County"}]},
                 change_type="add_offices").json()
    body = _approve(client, cr["id"]).json()
    assert len(body["office_ids"]) == 2
    for oid in body["office_ids"]:
        assert _rows(db_session, db_session.get(Office, oid)) == [(0, 216, None, "")]


def test_approval_is_idempotent(client, db_session, seeded):
    o = seeded["offices"]["cardio_pdvc"]
    cr = _submit(client, {"age_ranges": [{"min_age_months": 216, "under_age_months": None}]}, o.id).json()
    assert _approve(client, cr["id"]).status_code == 200
    assert _approve(client, cr["id"]).status_code == 200
    assert _rows(db_session, o) == [(216, None, None, "")]


def test_create_office_with_ranges(client, db_session, seeded):
    r = client.post("/offices", json={"provider_name": "Created With Ages", "age_ranges": [
        {"min_age_months": 60, "under_age_months": None}]}, headers=STEWARD)
    assert r.status_code == 201, r.text
    assert r.json()["ages_text"] == "Ages 5 and up"
    o = db_session.get(Office, r.json()["id"])
    assert set(BOTH) <= set(o.touched_fields)


def test_an_ages_only_direct_edit_writes_history_and_audit(client, db_session, seeded):
    o = seeded["offices"]["cardio_cranston"]
    r = _patch(client, o, {"age_ranges": [{"min_age_months": 216, "under_age_months": None},
                                          {"min_age_months": 0, "under_age_months": 36}]})
    assert r.status_code == 200, r.text
    row = db_session.query(ChangeRequest).filter_by(office_id=o.id, change_type="direct_edit").one()
    assert row.payload == {"age_ranges": [
        {"min_age_months": 0, "under_age_months": 36, "tag_id": None},
        {"min_age_months": 216, "under_age_months": None, "tag_id": None}]}
    ev = db_session.query(UsageEvent).filter_by(event_type="office.edited").all()
    assert any(e.details.get("office_id") == o.id and e.details.get("fields") == ["age_ranges"] for e in ev)


# ---------------------------------------------------------------------------
# History
# ---------------------------------------------------------------------------

def test_history_shows_kind_ages_never_a_plan(client, db_session, seeded):
    org = seeded["org"]
    cf = tag(db_session, org, "Family Program")
    o = seeded["offices"]["cardio_cranston"]
    db_session.commit()
    _patch(client, o, {"age_ranges": [{"min_age_months": 0, "under_age_months": 216},
                                      {"min_age_months": 216, "under_age_months": None, "tag_id": cf.id}]})
    events = client.get(f"/offices/{o.id}/history", headers=STEWARD).json()["events"]
    change = next(c for e in events for c in e["changes"] if c["field"] == "age_ranges")
    assert change["kind"] == "ages"
    assert change["after"] == "Children under 18 · Adults 18 and over (Family Program)"
    assert change["current"] == change["after"]
    assert change["still_applies"] is True

    # Same rows, other order, still applies (canonical sets, not text).
    _patch(client, o, {"age_ranges": [{"min_age_months": 0, "under_age_months": 264}]})
    events = client.get(f"/offices/{o.id}/history", headers=STEWARD).json()["events"]
    ages = [c for e in events for c in e["changes"] if c["field"] == "age_ranges"]
    assert ages[0]["still_applies"] is True
    assert ages[1]["still_applies"] is False
    assert all(c["kind"] == "ages" for c in ages)


def test_history_renders_an_empty_set_and_skips_the_flag(client, db_session, seeded):
    o = seeded["offices"]["cardio_pdvc"]
    _patch(client, o, {"age_ranges": [], "age_ranges_cleared": True})
    events = client.get(f"/offices/{o.id}/history", headers=STEWARD).json()["events"]
    fields = [c["field"] for e in events for c in e["changes"]]
    assert "age_ranges_cleared" not in fields
    change = next(c for e in events for c in e["changes"] if c["field"] == "age_ranges")
    assert change["after"] == "Not recorded"


def test_a_clinic_seed_row_renders_and_never_enters_the_queue(client, db_session, seeded):
    o = seeded["offices"]["cardio_cranston"]
    rng(db_session, o, 0, 228, origin="clinic_pedi_mark")
    db_session.add(ChangeRequest(
        org_id=seeded["org"].id, submitted_by=None, change_type="clinic_seed", office_id=o.id,
        payload={"age_ranges": [{"min_age_months": 0, "under_age_months": 228, "tag_id": None}]},
        changes_summary="Ages set from its Pedi mark (Birth through 18)", status="Applied",
    ))
    db_session.commit()
    events = client.get(f"/offices/{o.id}/history", headers=STEWARD).json()["events"]
    seed = next(e for e in events if e["change_type"] == "clinic_seed")
    assert seed["changes"][0]["kind"] == "ages"
    assert seed["changes"][0]["after"] == "Birth through 18"
    assert client.get("/history", params={"change_type": "clinic_seed"}, headers=STEWARD).status_code == 200
    assert all(c["change_type"] != "clinic_seed"
               for c in client.get("/change-requests", params={"status": "all"}, headers=STEWARD).json())


# ---------------------------------------------------------------------------
# The core refuses
# ---------------------------------------------------------------------------

def test_the_core_refuses_direct_edit_approval_and_bulk(client, db_session):
    core = Organization(name="Synthetic Core Org", slug="synthetic-core-org", kind="core")
    db_session.add(core)
    db_session.flush()
    db_session.add(User(org_id=core.id, username="corest", email="corest@example.org",
                        auth_email="corest@example.org", role=Role.steward))
    o = office(db_session, core, "Core Office")
    crs = [ChangeRequest(org_id=core.id, change_type=t, office_id=o.id,
                         office_ids=[o.id] if t == "bulk_update" else None,
                         payload={"age_ranges": [{"min_age_months": 0, "under_age_months": None}]},
                         status="Pending") for t in ("update", "bulk_update")]
    db_session.add_all(crs)
    db_session.commit()
    h = auth_headers("corest@example.org")
    r = client.patch(f"/offices/{o.id}", json={"age_ranges": []}, headers=h)
    assert r.status_code == 409
    for cr in crs:
        assert client.post(f"/change-requests/{cr.id}/approve", headers=h).status_code == 409
    assert db_session.query(AgeRange).filter_by(office_id=o.id).count() == 0


# ---------------------------------------------------------------------------
# The Pedi mark after the seed
# ---------------------------------------------------------------------------

def test_a_new_request_or_direct_edit_changing_the_mark_is_refused(client, seeded):
    o = seeded["offices"]["cardio_pdvc"]   # declined
    r = _submit(client, {"pedi": "accepted"}, o.id)
    assert r.status_code == 400 and r.json()["detail"] == PEDI_FROZEN
    r = _patch(client, o, {"pedi": "accepted"})
    assert r.status_code == 400 and r.json()["detail"] == PEDI_FROZEN
    b = seeded["offices"]["cardio_cranston"]   # accepted
    r = _submit(client, {"pedi": "accepted"}, change_type="bulk_update", office_ids=[o.id, b.id])
    assert r.status_code == 400 and r.json()["detail"] == PEDI_FROZEN
    for ct in ("add_office", "add_offices"):
        payload = {"provider_name": "Marked New", "pedi": "declined"}
        if ct == "add_offices":
            payload["locations"] = [{"location": "Waukesha", "region": "Waukesha County"}]
        r = _submit(client, payload, change_type=ct)
        assert r.status_code == 400 and r.json()["detail"] == PEDI_FROZEN


def test_resending_the_current_mark_is_accepted_and_dropped(client, db_session, seeded):
    o = seeded["offices"]["cardio_pdvc"]
    r = _patch(client, o, {"pedi": "declined", "phone": "262-555-0199"})
    assert r.status_code == 200, r.text
    row = db_session.query(ChangeRequest).filter_by(office_id=o.id, change_type="direct_edit").one()
    assert "pedi" not in row.payload
    r = _submit(client, {"pedi": "declined", "phone": "262-555-0198"}, o.id)
    assert r.status_code == 201
    assert "pedi" not in r.json()["payload"]


def test_create_office_refuses_a_mark_and_drops_unknown(client, db_session, seeded):
    before = db_session.query(Office).count()
    for mark in ("accepted", "declined"):
        r = client.post("/offices", json={"provider_name": "Marked Create", "pedi": mark}, headers=STEWARD)
        assert r.status_code == 400 and r.json()["detail"] == PEDI_FROZEN
    assert db_session.query(Office).count() == before
    r = client.post("/offices", json={"provider_name": "Unknown Create", "pedi": "unknown"}, headers=STEWARD)
    assert r.status_code == 201, r.text
    created = db_session.get(Office, r.json()["id"])
    assert "pedi" not in (created.touched_fields or {})
