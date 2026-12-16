"""`PATCH /me` merges `ui_prefs` key by key instead of replacing the object:
an omitted key stays, an explicit null clears its key, `nudge_reminder`
merges one level down, and its `shown_at` / `opened_at` only move forward
and never past the server's clock. The size ceiling is judged on the merged
object. The app still sends its whole object. Two saves at the same instant
are covered on a real Postgres in tests/test_me_prefs_merge_pg.py."""
from datetime import datetime, timedelta, timezone

from app.models import User

from .conftest import auth_headers

STAFF = auth_headers("staff@example.org")
T1 = "2026-10-01T12:00:00.000Z"
T2 = "2026-10-05T12:00:00.000Z"


def _patch(client, body, headers=STAFF):
    return client.patch("/me", json=body, headers=headers)


def _prefs(client, headers=STAFF):
    return client.get("/me", headers=headers).json()["ui_prefs"]


def _at(text):
    return datetime.fromisoformat(text)


def test_one_new_key_leaves_the_other_keys_in_place(client, seeded):
    assert _patch(client, {"ui_prefs": {"search_columns": ["fax"]}}).status_code == 200
    assert _patch(client, {"ui_prefs": {"nudge_reminder": {"shown_at": T1}}}).status_code == 200
    resp = _patch(client, {"ui_prefs": {"search_group_by": "practice"}})
    assert resp.status_code == 200
    assert resp.json()["ui_prefs"] == {
        "search_columns": ["fax"], "nudge_reminder": {"shown_at": T1}, "search_group_by": "practice"}


def test_a_stale_whole_object_does_not_roll_the_reminder_back(client, seeded):
    """The stale-tab case: a tab that loaded before the
    reminder showed saves another preference, sending its whole object with
    the older `shown_at`. The later stored time stays."""
    _patch(client, {"ui_prefs": {"search_columns": ["fax"], "nudge_reminder": {"shown_at": T2, "opened_at": T2}}})
    stale = {"search_columns": ["fax", "phone"], "nudge_reminder": {"shown_at": T1, "opened_at": T1}}
    resp = _patch(client, {"ui_prefs": stale})
    assert resp.status_code == 200
    assert resp.json()["ui_prefs"] == {
        "search_columns": ["fax", "phone"], "nudge_reminder": {"shown_at": T2, "opened_at": T2}}


def test_a_later_reminder_time_moves_forward(client, seeded):
    _patch(client, {"ui_prefs": {"nudge_reminder": {"shown_at": T1}}})
    resp = _patch(client, {"ui_prefs": {"nudge_reminder": {"shown_at": T2, "opened_at": T1}}})
    assert resp.json()["ui_prefs"]["nudge_reminder"] == {"shown_at": T2, "opened_at": T1}


def test_a_future_reminder_time_is_stored_as_the_servers_clock(client, seeded):
    before = datetime.now(timezone.utc)
    future = (before + timedelta(days=30)).isoformat()
    resp = _patch(client, {"ui_prefs": {"nudge_reminder": {"shown_at": future, "opened_at": future}}})
    after = datetime.now(timezone.utc)
    assert resp.status_code == 200
    stored = resp.json()["ui_prefs"]["nudge_reminder"]
    for key in ("shown_at", "opened_at"):
        assert before - timedelta(seconds=1) <= _at(stored[key]) <= after, stored


def test_a_future_time_already_stored_is_brought_back_when_sent_again(client, db_session, seeded):
    """A time stored earlier by a clock set ahead would silence the
    reminder for good; the next save that carries the key caps it."""
    staff = seeded["users"]["staff"]
    ahead = (datetime.now(timezone.utc) + timedelta(days=300)).isoformat()
    staff.ui_prefs = {"nudge_reminder": {"shown_at": ahead}}
    db_session.commit()
    resp = _patch(client, {"ui_prefs": {"nudge_reminder": {"shown_at": T1}}})
    assert _at(resp.json()["ui_prefs"]["nudge_reminder"]["shown_at"]) <= datetime.now(timezone.utc)


def test_an_unparseable_reminder_time_leaves_the_stored_one(client, seeded):
    _patch(client, {"ui_prefs": {"nudge_reminder": {"shown_at": T2, "opened_at": T2}}})
    for bad in ("not a time", "", None, 12345, ["2026-10-09"], "2026-13-45T99:00:00Z"):
        resp = _patch(client, {"ui_prefs": {"nudge_reminder": {"shown_at": bad, "opened_at": bad}}})
        assert resp.status_code == 200, (bad, resp.text)
        assert resp.json()["ui_prefs"]["nudge_reminder"] == {"shown_at": T2, "opened_at": T2}, bad


# These parse as ISO times, but
# turning them into UTC overflows the calendar (year 10000 / year 0).
OUT_OF_RANGE = ("9999-12-31T23:59:59-14:00", "0001-01-01T00:00:00+14:00")


def test_a_time_that_cannot_be_turned_into_utc_is_ignored_when_sent(client, seeded):
    _patch(client, {"ui_prefs": {"nudge_reminder": {"shown_at": T2, "opened_at": T2}}})
    for bad in OUT_OF_RANGE:
        resp = _patch(client, {"ui_prefs": {"nudge_reminder": {"shown_at": bad, "opened_at": bad}}})
        assert resp.status_code == 200, (bad, resp.text)
        assert resp.json()["ui_prefs"]["nudge_reminder"] == {"shown_at": T2, "opened_at": T2}, bad


def test_a_time_that_cannot_be_turned_into_utc_already_stored_never_blocks_a_save(client, db_session, seeded):
    """Stored by an earlier version of the API, which kept any string. Every later save that
    carries the key still answers 200: a usable incoming time replaces it, an
    unusable one leaves it, and a save of other keys keeps it."""
    staff = seeded["users"]["staff"]
    for bad in OUT_OF_RANGE:
        staff.ui_prefs = {"search_columns": ["fax"], "nudge_reminder": {"shown_at": bad, "opened_at": bad}}
        db_session.commit()
        resp = _patch(client, {"ui_prefs": {"nudge_reminder": {"shown_at": bad, "opened_at": bad}}})
        assert resp.status_code == 200, (bad, resp.text)
        assert resp.json()["ui_prefs"]["nudge_reminder"] == {"shown_at": bad, "opened_at": bad}, bad
        resp = _patch(client, {"ui_prefs": {"search_columns": ["phone"]}})
        assert resp.status_code == 200, (bad, resp.text)
        assert resp.json()["ui_prefs"] == {
            "search_columns": ["phone"], "nudge_reminder": {"shown_at": bad, "opened_at": bad}}, bad
        resp = _patch(client, {"ui_prefs": {"search_columns": ["phone"],
                                            "nudge_reminder": {"shown_at": T1, "opened_at": T1}}})
        assert resp.status_code == 200, (bad, resp.text)
        assert resp.json()["ui_prefs"]["nudge_reminder"] == {"shown_at": T1, "opened_at": T1}, bad
        db_session.expire_all()


def test_an_explicit_null_clears_only_the_key_it_names(client, seeded):
    _patch(client, {"ui_prefs": {"search_columns": ["fax"], "search_group_by": "practice",
                                 "nudge_reminder": {"shown_at": T1, "note": "x"}}})
    resp = _patch(client, {"ui_prefs": {"search_group_by": None, "nudge_reminder": {"note": None}}})
    assert resp.status_code == 200
    assert resp.json()["ui_prefs"] == {"search_columns": ["fax"], "nudge_reminder": {"shown_at": T1}}
    resp = _patch(client, {"ui_prefs": {"nudge_reminder": None}})
    assert resp.json()["ui_prefs"] == {"search_columns": ["fax"]}


def test_ui_prefs_null_still_clears_the_object(client, seeded):
    _patch(client, {"ui_prefs": {"search_columns": ["fax"], "nudge_reminder": {"shown_at": T1}}})
    resp = _patch(client, {"ui_prefs": None})
    assert resp.status_code == 200
    assert resp.json()["ui_prefs"] is None
    assert _prefs(client) is None


def test_a_body_without_ui_prefs_leaves_the_column_as_it_was(client, seeded):
    prefs = {"search_columns": ["fax"], "nudge_reminder": {"shown_at": T1, "opened_at": T2}}
    _patch(client, {"ui_prefs": prefs})
    resp = _patch(client, {"display_name": "Renamed Prefs"})
    assert resp.status_code == 200
    assert resp.json()["ui_prefs"] == prefs


def test_the_markup_guard_still_runs_on_a_merged_save(client, db_session, seeded):
    _patch(client, {"ui_prefs": {"search_columns": ["fax"]}})
    resp = _patch(client, {"ui_prefs": {"note": "<script>alert(1)</script>"}})
    assert resp.status_code == 422
    assert resp.json()["detail"][0]["type"] == "markup_refused"
    assert _prefs(client) == {"search_columns": ["fax"]}


def test_a_single_body_over_the_ceiling_is_still_refused(client, seeded):
    resp = _patch(client, {"ui_prefs": {"search_columns": ["x" * 5000]}})
    assert resp.status_code == 422
    assert _prefs(client) is None


def test_a_merged_object_over_the_ceiling_is_refused_and_writes_nothing(client, db_session, seeded):
    """Each body is under 4,000 characters; the merge would not be. Nothing
    from that request is written -- not the preferences, not the name."""
    a = {"a": "x" * 1500}
    b = {"b": "y" * 1500}
    assert _patch(client, {"ui_prefs": a}).status_code == 200
    assert _patch(client, {"ui_prefs": b}).status_code == 200
    resp = _patch(client, {"ui_prefs": {"c": "z" * 1500}, "display_name": "Should Not Save"})
    assert resp.status_code == 422
    assert resp.json()["detail"] == "That preference set is too large to save"
    db_session.expire_all()
    staff = db_session.get(User, seeded["users"]["staff"].id)
    assert staff.ui_prefs == {**a, **b}
    assert staff.display_name != "Should Not Save"
    # Clearing a key makes room again.
    assert _patch(client, {"ui_prefs": {"a": None, "c": "z" * 1500}}).status_code == 200
    assert _prefs(client) == {**b, "c": "z" * 1500}


def test_the_merged_ceiling_sentence_is_the_validators_own():
    """main.py keeps its own copy of the MeUpdate validator's sentence for the
    merged-size refusal. The two must stay the same words."""
    import pytest
    from pydantic import ValidationError

    from app import main
    from app.schemas import MeUpdate

    with pytest.raises(ValidationError) as caught:
        MeUpdate(ui_prefs={"a": "x" * 5000})
    assert caught.value.errors()[0]["ctx"]["error"].args[0] == main._UI_PREFS_TOO_LARGE
