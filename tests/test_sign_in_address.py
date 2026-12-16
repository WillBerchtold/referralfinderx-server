"""The pre-auth sign-in resolver: identifier in, one fixed shape out.

The answer never reflects what was
typed. It is always exactly {"sign_in": ...}, holding either the sign-in
address an account keeps on file (read from the database, never derived from
the input) or null. Null means "no mapping to offer": the sign-in form then
uses what the person typed, exactly as it did before the resolver existed.

Why: an answer that echoes the typed text (lower-cased) reads to a scanner's
boolean SQL injection rule (OWASP ZAP 40018) as a changed page. An answer that
holds no input also shows an onlooker less.

What a caller CAN learn is unchanged in kind: for a contact email they already
know, the sign-in address of that account. Existence otherwise only surfaces
at the identity provider, as the same "invalid credentials" a wrong password
produces.
"""
import pytest

from .conftest import auth_headers  # noqa: F401  (fixtures come via conftest)

SYNTHETIC = "users.referralfinderx.internal"

# Values a SQL injection scan sends (OWASP ZAP rule 40018), plus other probes.
PROBES = [
    "zap scan identifier",
    "zap scan identifier%",
    "zap scan identifierXYZABCDEFGHIJ",
    "zap scan identifier' AND '1'='1",
    "zap scan identifier' AND '1'='2",
    "ZAP@Example.org",
    "nobody@nowhere.example.org",
    "<script>alert(1)</script>@x.test",
    "staff",
    "  STAFF ",
]


def _resolve(client, identifier):
    resp = client.post("/sign-in-address", json={"identifier": identifier})
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert set(body) == {"sign_in"}
    return body["sign_in"]


@pytest.mark.parametrize("typed", PROBES)
def test_no_answer_ever_contains_what_was_typed(client, seeded, typed):
    resp = client.post("/sign-in-address", json={"identifier": typed})
    assert resp.status_code == 200
    text = resp.text.lower()
    for piece in {typed.strip().lower(), typed.strip().lower().split("@")[0]}:
        assert piece not in text, (typed, resp.text)


def test_every_unmapped_identifier_gets_the_identical_answer(client, seeded):
    answers = {client.post("/sign-in-address", json={"identifier": t}).content for t in PROBES}
    assert answers == {b'{"sign_in":null}'}


def test_a_username_gets_no_mapping_the_form_derives_it_itself(client, seeded):
    # The sign-in form never calls for a username (the web app resolves it
    # locally); answering null keeps the route total without echoing it.
    assert _resolve(client, "staff") is None


def test_known_contact_email_returns_that_accounts_sign_in_address(client, seeded, db_session):
    # A distinct synthetic sign-in identity, so the test sees the mapping
    # being read from the row, not derived from the input.
    staff = seeded["users"]["staff"]
    staff.auth_email = f"stf-7@{SYNTHETIC}"
    db_session.commit()
    assert _resolve(client, "staff@example.org") == f"stf-7@{SYNTHETIC}"


def test_known_contact_email_is_matched_case_insensitively(client, seeded, db_session):
    staff = seeded["users"]["staff"]
    staff.auth_email = f"stf-7@{SYNTHETIC}"
    db_session.commit()
    assert _resolve(client, "  Staff@Example.org ") == f"stf-7@{SYNTHETIC}"


def test_legacy_real_identity_account_gets_null_not_its_own_address_back(client, seeded):
    # Seeded accounts hold their real address as auth_email -- the old
    # email-invite shape. Handing it back would echo the input; null makes the
    # form use the typed address, which is that same identity.
    assert _resolve(client, "owner@example.org") is None


def test_unknown_email_answers_null_not_a_refusal(client, seeded):
    assert _resolve(client, "nobody@nowhere.example.org") is None


def test_unknown_and_known_responses_have_the_same_shape(client, seeded, db_session):
    staff = seeded["users"]["staff"]
    staff.auth_email = f"stf-7@{SYNTHETIC}"
    db_session.commit()
    known = client.post("/sign-in-address", json={"identifier": "staff@example.org"})
    unknown = client.post("/sign-in-address", json={"identifier": "ghost@example.org"})
    assert known.status_code == unknown.status_code == 200
    assert set(known.json()) == set(unknown.json()) == {"sign_in"}


def test_cross_tenant_addresses_resolve_by_the_same_rule(client, tenant_pair):
    # The route has no caller and therefore no tenant. Both organizations'
    # contact addresses resolve by the same rule.
    a = client.post("/sign-in-address", json={"identifier": "owner@example.org"})
    b = client.post("/sign-in-address", json={"identifier": "owner@second-tenant.example.org"})
    assert a.status_code == b.status_code == 200
    assert set(a.json()) == set(b.json()) == {"sign_in"}


def test_empty_identifier_is_refused(client, seeded):
    assert client.post("/sign-in-address", json={"identifier": "   "}).status_code == 422


def test_oversized_identifier_is_refused_by_the_schema(client, seeded):
    assert client.post("/sign-in-address", json={"identifier": "a" * 5000}).status_code == 422


def test_no_authentication_is_required(client, seeded):
    # By design -- it serves the sign-in form. The route audit records the
    # allow-listing; this pins the behavior.
    resp = client.post("/sign-in-address", json={"identifier": "anyone"})
    assert resp.status_code == 200
