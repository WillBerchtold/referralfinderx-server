"""A person's name can never be the engine's signature.

The engine signs its ticket messages "Data hygiene engine" and an edited draft
"<name> and Data hygiene engine". Once a person is deleted, their old messages
keep only the name, so a name of either shape would read as the engine. Every
door that sets a person's display name refuses both (case and spacing ignored)
with a 422 `markup_refused` that writes nothing; names that only look alike
still save. Every value here is synthetic.
"""
import pytest

from app import markup_guard, ticket_flow

from .conftest import auth_headers
from .test_markup_guard import CASES as MARKUP_CASES
from .test_phi_guard_routes import OWNER, _do, _table_counts

RESERVED = (
    "Data hygiene engine",
    "data hygiene engine",
    "  Data   hygiene engine ",
    "Jordan P. and Data hygiene engine",
    "Pat and DATA HYGIENE ENGINE",
    "Pat  and  Data hygiene engine",
)
ALLOWED = (
    "Data hygiene engineer",
    "Data hygiene engine team",
    "Pat and Data hygiene engines",
    "Pat Data hygiene engine",  # no " and ": not the shape a shared signature has
    "Pat Smith",
)
ROUTES = ("me_display_name", "user_update_display_name", "user_create_display_name")


def test_the_reserved_word_is_the_engines_signature():
    assert markup_guard.ENGINE_SIGNATURE == ticket_flow.ENGINE_NAME


@pytest.mark.parametrize("value", RESERVED)
def test_the_engines_signature_is_reserved(value):
    assert markup_guard.engine_signature_reserved(value)
    with pytest.raises(markup_guard.MarkupRefused) as refused:
        markup_guard.check_person_name("display_name", value)
    assert refused.value.message == markup_guard.RESERVED_NAME_MESSAGE


@pytest.mark.parametrize("value", ALLOWED)
def test_names_that_only_look_alike_pass(value):
    assert not markup_guard.engine_signature_reserved(value)
    markup_guard.check_person_name("display_name", value)


def test_a_person_name_still_keeps_the_name_rule():
    with pytest.raises(markup_guard.MarkupRefused) as refused:
        markup_guard.check_person_name("display_name", "<b>Pat</b>")
    assert refused.value.message == markup_guard.NAME_MESSAGE


@pytest.mark.parametrize("value", ("Data hygiene engine", "Jordan P. and Data hygiene engine"))
@pytest.mark.parametrize("case_name", ROUTES)
def test_every_name_door_refuses_the_signature(client, db_session, seeded, case_name, value):
    method, url, json_body, headers = MARKUP_CASES[case_name](client, db_session, seeded, value)
    before = _table_counts(db_session)
    resp = _do(client, method, url, json_body, headers)
    assert resp.status_code == 422, (case_name, resp.status_code, resp.text)
    detail = resp.json()["detail"]
    assert detail[0]["type"] == "markup_refused", detail
    assert detail[0]["msg"] == markup_guard.RESERVED_NAME_MESSAGE
    assert "input" not in detail[0]
    db_session.rollback()
    assert _table_counts(db_session) == before


@pytest.mark.parametrize("case_name", ("me_display_name", "user_update_display_name"))
def test_a_lookalike_name_still_saves(client, db_session, seeded, case_name):
    method, url, json_body, headers = MARKUP_CASES[case_name](client, db_session, seeded, "Data hygiene engineer")
    resp = _do(client, method, url, json_body, headers)
    assert resp.status_code == 200, (case_name, resp.status_code, resp.text)


def test_a_stored_name_resent_unchanged_still_saves(client, db_session, seeded):
    """Like the name rule: only a changed name is checked, so a legacy row is never locked out."""
    staff = seeded["users"]["staff"]
    staff.display_name = "Data hygiene engine"
    db_session.commit()
    resp = client.patch(f"/users/{staff.id}", json={"display_name": "Data hygiene engine"},
                        headers=auth_headers(OWNER))
    assert resp.status_code == 200, resp.text
