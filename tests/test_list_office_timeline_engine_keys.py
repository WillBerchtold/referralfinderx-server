"""The clinic's "Office from your list" timeline (`history._changes`) never shows
the `clinic_list` payload keys that are for the engine's check only: `state`, `postal_code` and
`typed_specialty`. A row without them reads byte-equal to a timeline made before those keys existed. Fictional data only.
"""
from __future__ import annotations

import json
from datetime import datetime, timezone

BASE = {"provider_name": "Example Sleep Center", "specialty": "Pulmonology", "subspecialty": "",
        "location": "Caledonia", "phone": "262-555-0128", "fax": "", "pedi": "unknown", "spanish": "accepted",
        "address_line": "317 Starling St", "website": "https://example.org"}

# Captured from history._changes for BASE before the engine-only keys were hidden: the timeline must stay byte-equal.
GOLDEN = ('[{"field": "provider_name", "kind": "field", "after": "Example Sleep Center", "current": null, '
          '"still_applies": null}, {"field": "specialty", "kind": "field", "after": "Pulmonology", "current": null, '
          '"still_applies": null}, {"field": "subspecialty", "kind": "field", "after": "", "current": null, '
          '"still_applies": null}, {"field": "location", "kind": "field", "after": "Caledonia", "current": null, '
          '"still_applies": null}, {"field": "phone", "kind": "field", "after": "262-555-0128", "current": null, '
          '"still_applies": null}, {"field": "fax", "kind": "field", "after": "", "current": null, '
          '"still_applies": null}, {"field": "pedi", "kind": "field", "after": "unknown", "current": null, '
          '"still_applies": null}, {"field": "spanish", "kind": "field", "after": "accepted", "current": null, '
          '"still_applies": null}, {"field": "address_line", "kind": "field", "after": "317 Starling St", '
          '"current": null, "still_applies": null}, {"field": "website", "kind": "field", '
          '"after": "https://example.org", "current": null, "still_applies": null}]')

HIDDEN = {"state", "postal_code", "typed_specialty"}


def _cr(payload, change_type="clinic_list"):
    from app.models import ChangeRequest
    return ChangeRequest(change_type=change_type, payload=payload)


def test_a_row_without_the_engine_keys_is_byte_equal_to_before():
    from app.routers.history import _changes
    assert json.dumps(_changes(_cr(dict(BASE)), None)) == GOLDEN


def test_state_postal_code_and_typed_specialty_make_no_timeline_rows():
    from app.routers.history import _changes
    payload = dict(BASE, state="WI", postal_code="53108", typed_specialty="Pulm / Sleep")
    rows = _changes(_cr(payload), None)
    assert not HIDDEN & {r["field"] for r in rows}
    assert json.dumps(rows) == GOLDEN


def test_a_real_list_office_timeline_shows_the_stored_specialty_and_no_engine_keys(db_session):
    from app import list_import_add
    from app.list_import import ListLead
    from app.models import ChangeRequest, Organization, Town
    from app.routers.history import _changes

    org = Organization(name="Timeline Fictional Clinic", slug="timeline-fictional")
    db_session.add(org)
    db_session.flush()
    db_session.add(Town(org_id=org.id, name="Caledonia", state="WI", county="Racine"))
    db_session.commit()
    lead = ListLead(row_no=1, provider_name="Joint Example Sleep Center", location="Caledonia",
                    phone="262-555-0129", state="WI", specialty="Pulm / Sleep", postal_code="53108")
    (office,) = list_import_add.add_list_offices(db_session, org, [lead], ["WI"],
                                                 at=datetime.now(timezone.utc)).added
    db_session.commit()
    cr = db_session.query(ChangeRequest).filter(ChangeRequest.office_id == office.id).one()
    assert HIDDEN <= set(cr.payload)                      # the stored payload still has them
    rows = _changes(cr, office)
    assert not HIDDEN & {r["field"] for r in rows}
    (spec,) = [r for r in rows if r["field"] == "specialty"]
    assert spec["after"] == "Pulmonology" and spec["still_applies"] is True
