"""A person's name can never be the system's own.

What ReferralFinderX does by itself reads "ReferralFinderX (automatic)"; older
rows and ticket messages may hold the names earlier versions used, alone or as
"<name> and Data hygiene engine". A person named any of those ways would read
as the system. Every door that sets a person's display name refuses them
(capitals, spacing and brackets ignored) with a 422 `markup_refused` that
writes nothing; names that only look alike still save. Every value here is
synthetic.
"""
import pytest

from app import markup_guard, system_name

from .conftest import auth_headers
from .test_markup_guard import CASES as MARKUP_CASES
from .test_phi_guard_routes import OWNER, _do, _table_counts

RESERVED = (
    "ReferralFinderX (automatic)",
    "referralfinderx  (AUTOMATIC)",
    "ReferralFinderX(automatic)",
    "ReferralFinderX automatic",
    "Pat and ReferralFinderX (automatic)",
    "ReferralFinderX data hygiene engine",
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
    "Pat Smith (automatic referrals)",
    "",
)
ROUTES = ("me_display_name", "user_update_display_name", "user_create_display_name")


def test_the_shown_name_and_every_earlier_one_are_reserved():
    for name in (system_name.SYSTEM_NAME, *system_name.EARLIER_SYSTEM_NAMES):
        assert system_name.reserved(name)
        assert system_name.reserved(f"Pat Smith and {name}")


def test_the_refusal_is_in_plain_words():
    assert markup_guard.RESERVED_NAME_MESSAGE == "That name is reserved for what ReferralFinderX does by itself."


@pytest.mark.parametrize("value", RESERVED)
def test_the_systems_name_is_reserved(value):
    assert system_name.reserved(value)
    with pytest.raises(markup_guard.MarkupRefused) as refused:
        markup_guard.check_person_name("display_name", value)
    assert refused.value.message == markup_guard.RESERVED_NAME_MESSAGE


@pytest.mark.parametrize("value", ALLOWED)
def test_names_that_only_look_alike_pass(value):
    assert not system_name.reserved(value)
    markup_guard.check_person_name("display_name", value)


def test_a_person_name_still_keeps_the_name_rule():
    with pytest.raises(markup_guard.MarkupRefused) as refused:
        markup_guard.check_person_name("display_name", "<b>Pat</b>")
    assert refused.value.message == markup_guard.NAME_MESSAGE


@pytest.mark.parametrize("value", ("ReferralFinderX (automatic)", "Data hygiene engine",
                                   "Jordan P. and Data hygiene engine"))
@pytest.mark.parametrize("case_name", ROUTES)
def test_every_name_door_refuses_the_systems_name(client, db_session, seeded, case_name, value):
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
