import pytest

"""GET /vocabulary/suggest.

Answers from the shared vocabulary file only: no table, no org, no id. Bad
parameters answer 400 in plain words, never 422.
"""
from app import vocabulary
from app.models import Organization, User

from .conftest import auth_headers


def _get(client, headers, **params):
    return client.get("/vocabulary/suggest", params=params, headers=headers)


def _staff(client):
    return auth_headers("staff@example.org")


# --- bad parameters: 400 in plain words, never 422 ----------------------------


def test_bad_kind_is_400_in_plain_words(client, seeded):
    resp = _get(client, _staff(client), kind="foo", q="gi")
    assert resp.status_code == 400, resp.text
    assert "kind must be one of" in resp.json()["detail"]


def test_missing_kind_is_400(client, seeded):
    resp = _get(client, _staff(client), q="gi")
    assert resp.status_code == 400, resp.text


def test_blank_q_is_400(client, seeded):
    for q in ["", "   "]:
        resp = _get(client, _staff(client), kind="specialty", q=q)
        assert resp.status_code == 400, resp.text
        assert "Type 1 to 80 characters" in resp.json()["detail"]


def test_missing_q_is_400(client, seeded):
    resp = _get(client, _staff(client), kind="specialty")
    assert resp.status_code == 400, resp.text


def test_81_character_q_is_400(client, seeded):
    resp = _get(client, _staff(client), kind="specialty", q="g" * 81)
    assert resp.status_code == 400, resp.text
    assert "Type 1 to 80 characters" in resp.json()["detail"]


def test_80_character_q_is_not_a_length_refusal(client, seeded):
    resp = _get(client, _staff(client), kind="specialty", q="g" * 80)
    assert resp.status_code == 200, resp.text


def test_bad_limit_is_400(client, seeded):
    for limit in ["0", "21", "many"]:
        resp = _get(client, _staff(client), kind="specialty", q="gi", limit=limit)
        assert resp.status_code == 400, resp.text


def test_limit_one_returns_at_most_one(client, seeded):
    resp = _get(client, _staff(client), kind="specialty", q="a", limit="1")
    assert resp.status_code == 200, resp.text
    assert len(resp.json()["matches"]) <= 1


# --- the answers --------------------------------------------------------------


def test_gi_suggests_gastroenterology_with_the_spelling_matched(client, seeded):
    resp = _get(client, _staff(client), kind="specialty", q="gi")
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["kind"] == "specialty"
    assert body["q"] == "gi"
    by_canonical = {m["canonical"]: m for m in body["matches"]}
    assert by_canonical["Gastroenterology"]["matched"] == "GI"
    assert by_canonical["Gastroenterology"]["key"] == "specialty:gastroenterology"


def test_match_shape(client, seeded):
    resp = _get(client, _staff(client), kind="specialty", q="gi")
    assert resp.status_code == 200, resp.text
    for match in resp.json()["matches"]:
        assert set(match) >= {
            "key", "canonical", "kind", "rule", "matched",
            "stands_for", "note", "look_alikes",
        }


def test_joint_returns_both_stands_for_in_order(client, seeded):
    resp = _get(client, _staff(client), kind="specialty", q="PT/OT")
    assert resp.status_code == 200, resp.text
    by_canonical = {m["canonical"]: m for m in resp.json()["matches"]}
    assert [s["canonical"] for s in by_canonical["PT/OT"]["stands_for"]] == [
        "Physical Therapy",
        "Occupational Therapy",
    ]


@pytest.mark.usefixtures("filled_reserved_list")
def test_radiology_never_appears(client, seeded):
    for q in ["radiology", "imaging"]:
        resp = _get(client, _staff(client), kind="specialty", q=q)
        assert resp.status_code == 200, resp.text
        assert all(m["canonical"] != "Radiology" for m in resp.json()["matches"]), q


def test_imt_and_that_never_appear(client, seeded):
    for q in ["imt", "that", "a"]:
        resp = _get(client, _staff(client), kind="specialty", q=q, limit="20")
        assert resp.status_code == 200, resp.text
        for match in resp.json()["matches"]:
            blob = " ".join([
                match["key"], match["canonical"], match["matched"],
                *[s["canonical"] for s in match["stands_for"]],
            ])
            assert "IMT" not in blob.split(), blob
            assert "THAT" not in blob.split(), blob


def test_reserved_targets_stay_out_of_look_alikes_and_stands_for(
    client, seeded, monkeypatch,
):
    from app.vocabulary import Vocabulary

    fixture = Vocabulary([
        {
            "key": "specialty:testology", "kind": "specialty",
            "canonical": "Testology", "replaces": [], "rule": "canonical",
            "stands_for": [], "look_alikes": ["specialty:reserved-x"],
            "reserved": False,
        },
        {
            "key": "specialty:test-joint", "kind": "specialty",
            "canonical": "Test Joint", "replaces": [], "rule": "joint",
            "stands_for": ["specialty:testology", "specialty:reserved-x"],
            "look_alikes": [], "reserved": False,
        },
        {
            "key": "specialty:reserved-x", "kind": "specialty",
            "canonical": "Reserved X", "replaces": [], "rule": "canonical",
            "stands_for": [], "look_alikes": [], "reserved": True,
        },
    ])
    monkeypatch.setattr(
        "app.routers.vocabulary.vocabulary.load", lambda path=None: fixture
    )
    resp = _get(client, _staff(client), kind="specialty", q="test", limit="20")
    assert resp.status_code == 200, resp.text
    by_canonical = {m["canonical"]: m for m in resp.json()["matches"]}
    assert set(by_canonical) == {"Testology", "Test Joint"}
    assert by_canonical["Testology"]["look_alikes"] == []
    assert [s["canonical"] for s in by_canonical["Test Joint"]["stands_for"]] == [
        "Testology"
    ]


def test_no_match_is_reserved(client, seeded):
    resp = _get(client, _staff(client), kind="specialty", q="a", limit="20")
    assert resp.status_code == 200, resp.text
    for match in resp.json()["matches"]:
        assert vocabulary.entry(match["key"]).reserved is False, match["key"]


# --- who can call it ----------------------------------------------------------


def test_lite_can_call_it(client, seeded):
    resp = _get(client, auth_headers("lite@example.org"), kind="specialty", q="gi")
    assert resp.status_code == 200, resp.text


def test_unauthenticated_is_401(client, seeded):
    resp = client.get("/vocabulary/suggest", params={"kind": "specialty", "q": "gi"})
    assert resp.status_code == 401, resp.text


def test_answer_is_identical_for_two_orgs(client, seeded, db_session):
    other = Organization(name="Second Clinic", slug="second-clinic-suggest")
    db_session.add(other)
    db_session.flush()
    db_session.add(User(
        org_id=other.id, username="other-staff", email="other-staff@example.org",
        auth_email="other-staff@example.org", role="staff",
    ))
    db_session.commit()
    first = _get(client, _staff(client), kind="specialty", q="gi").json()
    second = _get(
        client, auth_headers("other-staff@example.org"), kind="specialty", q="gi"
    ).json()
    assert first == second


# --- kind=tag and exact ------------------------------------------------------------


def test_kind_tag_mixes_kinds(client, seeded):
    resp = _get(client, _staff(client), kind="tag", q="allergy", limit="20")
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["kind"] == "tag"
    assert body["q"] == "allergy"
    kinds = {m["kind"] for m in body["matches"]}
    assert len(kinds) >= 2, kinds
    assert kinds <= {"subspecialty", "procedure", "condition", "test", "service"}
    for match in body["matches"]:
        assert isinstance(match["exact"], bool)


def test_exact_true_for_obgyn(client, seeded):
    resp = _get(client, _staff(client), kind="specialty", q="OBGYN")
    assert resp.status_code == 200, resp.text
    by_canonical = {m["canonical"]: m for m in resp.json()["matches"]}
    assert by_canonical["Obstetrics and Gynecology"]["exact"] is True
    assert by_canonical["Obstetrics and Gynecology"]["key"] == (
        "specialty:obstetrics-and-gynecology")


def test_exact_true_for_joint_pt_ot(client, seeded):
    resp = _get(client, _staff(client), kind="specialty", q="PT/OT")
    assert resp.status_code == 200, resp.text
    by_canonical = {m["canonical"]: m for m in resp.json()["matches"]}
    assert by_canonical["PT/OT"]["exact"] is True


def test_echo_is_never_exact(client, seeded):
    resp = _get(client, _staff(client), kind="test", q="Echo", limit="20")
    assert resp.status_code == 200, resp.text
    assert resp.json()["matches"], resp.json()
    assert all(m["exact"] is False for m in resp.json()["matches"])


def test_kind_tag_never_reserved(client, seeded):
    resp = _get(client, _staff(client), kind="tag", q="a", limit="20")
    assert resp.status_code == 200, resp.text
    for match in resp.json()["matches"]:
        assert vocabulary.entry(match["key"]).reserved is False, match["key"]


def test_bad_kind_uses_the_new_words(client, seeded):
    resp = _get(client, _staff(client), kind="bogus", q="gi")
    assert resp.status_code == 400, resp.text
    assert resp.json()["detail"] == (
        "kind must be one of: specialty, subspecialty, procedure, "
        "condition, test, service, tag")


def test_exact_entry_is_first_inside_limit(client, seeded, monkeypatch):
    from app.vocabulary import Vocabulary

    fixture = Vocabulary([
        {
            "key": "test:qzz-start", "kind": "test",
            "canonical": "Qzz Start", "replaces": [], "rule": "canonical",
            "stands_for": [], "look_alikes": [], "reserved": False,
        },
        {
            "key": "test:end-qzz", "kind": "test",
            "canonical": "End Qzz", "replaces": ["qzz"], "rule": "canonical",
            "stands_for": [], "look_alikes": [], "reserved": False,
        },
    ], {"test:qzz-start": -10, "test:end-qzz": 10})
    monkeypatch.setattr(
        "app.routers.vocabulary.vocabulary.load", lambda path=None: fixture
    )
    # "qzz" names "End Qzz" exactly (a replaces spelling) but the suggest
    # order leads with the prefix "Qzz Start". The exact entry still comes
    # first, even inside limit=1.
    resp = _get(client, _staff(client), kind="test", q="qzz", limit="2")
    assert resp.status_code == 200, resp.text
    matches = resp.json()["matches"]
    assert [m["canonical"] for m in matches] == ["End Qzz", "Qzz Start"]
    assert [m["exact"] for m in matches] == [True, False]
    resp = _get(client, _staff(client), kind="test", q="qzz", limit="1")
    assert [m["canonical"] for m in resp.json()["matches"]] == ["End Qzz"]


def test_kind_tag_echocardiography_is_exact(client, seeded):
    resp = _get(client, _staff(client), kind="tag", q="Echocardiography",
                limit="1")
    assert resp.status_code == 200, resp.text
    matches = resp.json()["matches"]
    assert len(matches) == 1
    assert matches[0]["key"] == "test:echocardiography"
    assert matches[0]["exact"] is True


def test_kind_tag_exact_first_and_reserved_never_exact(
    client, seeded, monkeypatch,
):
    from app.vocabulary import Vocabulary

    rows = [
        {
            "key": "test:qzz-start", "kind": "test",
            "canonical": "Qzz Start", "replaces": [], "rule": "canonical",
            "stands_for": [], "look_alikes": [], "reserved": False,
        },
        {
            "key": "procedure:end-qzz", "kind": "procedure",
            "canonical": "End Qzz", "replaces": ["qzz"], "rule": "canonical",
            "stands_for": [], "look_alikes": [], "reserved": False,
        },
    ]
    fixture = Vocabulary(
        rows, {"test:qzz-start": -10, "procedure:end-qzz": 10})
    monkeypatch.setattr(
        "app.routers.vocabulary.vocabulary.load", lambda path=None: fixture
    )
    # "qzz" names "End Qzz" exactly but the suggest order leads with the
    # prefix "Qzz Start". The exact entry still comes first at limit=1.
    resp = _get(client, _staff(client), kind="tag", q="qzz", limit="1")
    assert resp.status_code == 200, resp.text
    matches = resp.json()["matches"]
    assert [m["canonical"] for m in matches] == ["End Qzz"]
    assert [m["exact"] for m in matches] == [True]
    # A reserved exact hit is never offered as exact.
    rows[1]["reserved"] = True
    monkeypatch.setattr(
        "app.routers.vocabulary.vocabulary.load",
        lambda path=None: Vocabulary(rows),
    )
    resp = _get(client, _staff(client), kind="tag", q="qzz", limit="20")
    assert resp.status_code == 200, resp.text
    assert all(m["exact"] is False for m in resp.json()["matches"])
