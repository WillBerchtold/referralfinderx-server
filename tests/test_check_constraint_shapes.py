"""PATCH /offices/{id} with a website not starting http(s):// must not answer 500: the Postgres check constraint
ck_offices_website_url refuses the write, so the API checks the shape first. Postgres carries three such checks that
only migrations add (website, postal code, provider name), so the SQLite and create_all copies never show them.

Pass: each shape is refused before the write with a 400 in plain words (offices create/edit, change-request submit);
a well-shaped value still saves; and a check constraint the routes do not know of answers 422, never 500.
"""
import logging

import pytest

from app import phi_guard

from .conftest import auth_headers
from .test_hardening import _raising_route


@pytest.mark.parametrize("fields, words", [
    ({"website": "example.com"}, "website must start with http:// or https://"),
    ({"website": "HTTPS://example.com"}, "website must start with http:// or https://"),
    ({"website": "ftp://example.com"}, "website must start with http:// or https://"),
    ({"postal_code": "0286"}, "postal_code must be a five-digit ZIP"),
    ({"postal_code": "53005-12"}, "postal_code must be a five-digit ZIP"),
    ({"postal_code": "53005\n"}, "postal_code must be a five-digit ZIP"),
    ({"provider_name": " Downtown"}, "provider_name cannot be empty or start or end with a space"),
    ({"provider_name": ""}, "provider_name cannot be empty or start or end with a space"),
])
def test_each_production_check_is_refused_in_words(fields, words):
    assert phi_guard.office_shape_problem(fields).startswith(words)


@pytest.mark.parametrize("fields", [
    {"website": ""}, {"website": "https://example.org/a"}, {"website": "http://example.org"},
    {"postal_code": ""}, {"postal_code": "53005"}, {"postal_code": "53005-1234"},
    {"provider_name": "Dunholt Cardiology"}, {"notes": " anything "}, {"website": None}, {},
])
def test_well_shaped_or_absent_values_pass(fields):
    assert phi_guard.office_shape_problem(fields) is None


def _office(seeded):
    return seeded["offices"]["cardio_pdvc"]


def test_patch_office_with_a_bare_website_follows_the_https_prefix_rule(client, seeded, db_session):
    # no scheme typed -> https:// in front, saved, never a 500
    office = _office(seeded)
    resp = client.patch(f"/offices/{office.id}", json={"website": "example.com"},
                        headers=auth_headers("steward@example.org"))
    assert resp.status_code == 200, resp.text
    db_session.refresh(office)
    assert office.website == "https://example.com"


@pytest.mark.parametrize("value", ["ftp://example.com", "javascript:alert(1)", "https://", "not a site"])
def test_patch_office_with_a_website_that_is_no_web_address_is_a_422_and_unchanged(client, seeded, db_session,
                                                                                    value):
    office = _office(seeded)
    before = office.website
    resp = client.patch(f"/offices/{office.id}", json={"website": value},
                        headers=auth_headers("steward@example.org"))
    assert resp.status_code == 422, resp.text
    assert "website must be a web address" in resp.json()["detail"]
    assert resp.json()["detail"] == "website must be a web address starting with http:// or https://"
    db_session.refresh(office)
    assert office.website == before


def test_patch_office_with_a_good_website_still_saves(client, seeded, db_session):
    office = _office(seeded)
    resp = client.patch(f"/offices/{office.id}", json={"website": "https://example.org"},
                        headers=auth_headers("steward@example.org"))
    assert resp.status_code == 200, resp.text
    db_session.refresh(office)
    assert office.website == "https://example.org"


def test_patch_office_never_writes_a_postal_code(client, seeded, db_session):
    # OfficeUpdate has no postal_code (app/schemas.py): the edit ignores it, so this route cannot reach
    # ck_offices_postal_code; the shared check still covers any door that does carry it.
    office = _office(seeded)
    before = office.postal_code
    resp = client.patch(f"/offices/{office.id}", json={"postal_code": "abcde"},
                        headers=auth_headers("steward@example.org"))
    assert resp.status_code == 200
    db_session.refresh(office)
    assert office.postal_code == before


def test_a_check_constraint_the_routes_do_not_know_answers_422_never_500(client, seeded, caplog):
    from sqlalchemy.exc import DBAPIError

    secret = "MRN-000-11-2222"
    orig = Exception(f'new row for relation "offices" violates check constraint "ck_x" {secret}')
    orig.pgcode = "23514"
    route = _raising_route("/__test_check__", DBAPIError("UPDATE offices SET website=%s", {}, orig))
    client.app.router.routes.append(route)
    try:
        with caplog.at_level(logging.WARNING):
            resp = client.get("/__test_check__")
    finally:
        client.app.router.routes.remove(route)
    assert resp.status_code == 422
    assert resp.json() == {"detail": "That value is not allowed here."}
    assert secret not in caplog.text and secret not in resp.text


def test_a_unique_key_the_routes_do_not_map_answers_409_never_500(client, seeded, caplog):
    # POST /specialties meets uq_specialties_org_name (Postgres-only) -> must not be a 500
    from sqlalchemy.exc import DBAPIError

    secret = "MRN-000-11-2222"
    orig = Exception(f'duplicate key value violates unique constraint "uq_specialties_org_name" {secret}')
    orig.pgcode = "23505"
    route = _raising_route("/__test_unique__", DBAPIError("INSERT INTO specialties", {}, orig))
    client.app.router.routes.append(route)
    try:
        with caplog.at_level(logging.WARNING):
            resp = client.get("/__test_unique__")
    finally:
        client.app.router.routes.remove(route)
    assert resp.status_code == 409
    assert resp.json() == {"detail": "That already exists."}
    assert secret not in caplog.text and secret not in resp.text


def test_a_foreign_key_refusal_answers_409_never_500(client, seeded, caplog):
    # DELETE /specialties/{name}?replacement=..., PATCH /specialties/rename
    # and POST /offices racing each other in one clinic can meet a foreign key (pgcode 23503) -> must not be a 500
    from sqlalchemy.exc import DBAPIError

    secret = "MRN-000-11-3333"
    for pgcode in ("23503", "23001"):
        orig = Exception(f'insert or update violates foreign key constraint "fk_office_specialties_spec" {secret}')
        orig.pgcode = pgcode
        route = _raising_route("/__test_fk__", DBAPIError("DELETE FROM specialties", {}, orig))
        client.app.router.routes.append(route)
        try:
            with caplog.at_level(logging.WARNING):
                resp = client.get("/__test_fk__")
        finally:
            client.app.router.routes.remove(route)
        assert resp.status_code == 409, pgcode
        assert resp.json() == {"detail": "That changed while you were working. Refresh and try again."}
        assert secret not in caplog.text and secret not in resp.text


def test_a_number_out_of_range_answers_422_never_500(client, seeded, caplog):
    # GET /offices?offset=9223372036854775808
    # (2**63) -> Postgres 22003 'bigint out of range'; 2**63-1 answers 200. Every list route's offset has ge=0
    # and no upper bound (notes, offices, offices/groups, history, logs, contributors/awards, quality/worklists...).
    # The request is at fault and nothing was read or written: a 422, never a 500.
    from sqlalchemy.exc import DBAPIError

    secret = "MRN-000-11-4444"
    orig = Exception(f'bigint out of range {secret}')
    orig.pgcode = "22003"
    route = _raising_route("/__test_range__", DBAPIError("SELECT ... OFFSET %(param_1)s", {}, orig))
    client.app.router.routes.append(route)
    try:
        with caplog.at_level(logging.WARNING):
            resp = client.get("/__test_range__")
    finally:
        client.app.router.routes.remove(route)
    assert resp.status_code == 422
    assert resp.json() == {"detail": "That number is out of range."}
    assert secret not in caplog.text and secret not in resp.text


def test_a_huge_offset_is_refused_before_any_sql(client, seeded):
    # The same case at the source: a page offset past 2**63-1 cannot be a real page; the route refuses it with a 422
    for route in ("/offices", "/offices/groups", "/notes", "/history", "/logs"):
        resp = client.get(route, params={"offset": 2**63}, headers=auth_headers("owner@example.org"))
        assert resp.status_code == 422, (route, resp.status_code)
        ok = client.get(route, params={"offset": 1_000_000}, headers=auth_headers("owner@example.org"))
        assert ok.status_code != 422, (route, ok.status_code, ok.text[:200])
