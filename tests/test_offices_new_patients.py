"""New patients honors Show unknown.

New patients is on by default. A strict `== accepted` would have
dropped every office whose status was never recorded from every default
search, so while Show unknown is on the filter admits `unknown` as well.
Declined never shows while the filter is on. Pedi, Spanish and Adults stay
strict; that is deliberate and pinned here too.
"""
from app.models import Office, Status

from .conftest import auth_headers

STAFF = "staff@example.org"


def _rows(response):
    body = response.json()
    return body if isinstance(body, list) else body.get("rows", body.get("items", []))


def _ids(response):
    return {o["id"] for o in _rows(response)}


def _three(seeded, db_session):
    """accepted, unknown, declined -- all Cardiology, all open."""
    o_acc = seeded["offices"]["cardio_pdvc"]
    o_unk = seeded["offices"]["cardio_cranston"]
    o_acc.new_patients = Status.accepted
    o_unk.new_patients = Status.unknown
    o_dec = Office(
        org_id=seeded["org"].id, provider_name="Brindlecove Cardiology", specialty="Cardiology",
        location="Caledonia", new_patients=Status.declined,
    )
    db_session.add(o_dec)
    db_session.commit()
    return o_acc, o_unk, o_dec


def test_with_show_unknown_the_unasked_offices_stay_in(client, seeded, db_session):
    o_acc, o_unk, o_dec = _three(seeded, db_session)
    r = client.get("/offices?specialty=Cardiology&new_patients=true&show_unknown=true",
                   headers=auth_headers(STAFF))
    assert r.status_code == 200, r.text
    assert _ids(r) == {o_acc.id, o_unk.id}


def test_without_show_unknown_only_accepted_offices_show(client, seeded, db_session):
    o_acc, o_unk, o_dec = _three(seeded, db_session)
    r = client.get("/offices?specialty=Cardiology&new_patients=true&show_unknown=false",
                   headers=auth_headers(STAFF))
    assert r.status_code == 200, r.text
    assert _ids(r) == {o_acc.id}


def test_declined_never_shows_while_the_filter_is_on(client, seeded, db_session):
    o_acc, o_unk, o_dec = _three(seeded, db_session)
    for flag in ("true", "false"):
        r = client.get(f"/offices?specialty=Cardiology&new_patients=true&show_unknown={flag}",
                       headers=auth_headers(STAFF))
        assert o_dec.id not in _ids(r)


def test_with_the_filter_off_everyone_shows(client, seeded, db_session):
    o_acc, o_unk, o_dec = _three(seeded, db_session)
    r = client.get("/offices?specialty=Cardiology&show_unknown=true", headers=auth_headers(STAFF))
    assert _ids(r) == {o_acc.id, o_unk.id, o_dec.id}


def test_the_grouped_view_agrees(client, seeded, db_session):
    """/offices/groups takes the same filters and must answer about the same rows."""
    o_acc, o_unk, o_dec = _three(seeded, db_session)
    r = client.get("/offices/groups?specialty=Cardiology&new_patients=true&show_unknown=true",
                   headers=auth_headers(STAFF))
    assert r.status_code == 200, r.text
    sites = {s["id"] for g in _rows(r) for s in g.get("sites", [])}
    assert sites == {o_acc.id, o_unk.id}


def test_pedi_stays_strict(client, seeded, db_session):
    """`pedi_only` is the
    Child chip. Only the office marked Pedi yes is shown with Show unknown
    off (`likely`); with it on, the unmarked offices follow under the "not
    recorded" divider instead of being dropped."""
    o_acc, o_unk, o_dec = _three(seeded, db_session)
    o_acc.pedi = Status.accepted
    o_unk.pedi = Status.unknown
    db_session.commit()
    r = client.get("/offices?specialty=Cardiology&pedi_only=true&show_unknown=false",
                   headers=auth_headers(STAFF))
    assert _ids(r) == {o_acc.id}
    r = client.get("/offices?specialty=Cardiology&pedi_only=true&show_unknown=true",
                   headers=auth_headers(STAFF))
    rows = _rows(r)
    assert rows[0]["id"] == o_acc.id and rows[0]["age_match"] == "likely"
    assert {o["age_match"] for o in rows[1:]} == {"not_recorded"}
