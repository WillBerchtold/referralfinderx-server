from .conftest import auth_headers
from ._specialty_links import turn_on_specialty_links


def test_tutorial_starts_undismissed_and_can_be_dismissed(client, seeded):
    """Null is what makes the walkthrough run, so a new account must report
    null -- and dismissing must survive the round trip, since this is the only
    thing standing between a returning user and the tour every sign-in."""
    assert client.get("/me", headers=auth_headers("staff@example.org")).json()["tutorial_dismissed_at"] is None

    resp = client.patch("/me", json={"tutorial_dismissed": True}, headers=auth_headers("staff@example.org"))
    assert resp.status_code == 200
    assert resp.json()["tutorial_dismissed_at"] is not None

    assert client.get("/me", headers=auth_headers("staff@example.org")).json()["tutorial_dismissed_at"] is not None


def test_tutorial_can_be_re_armed(client, seeded):
    headers = auth_headers("staff@example.org")
    client.patch("/me", json={"tutorial_dismissed": True}, headers=headers)
    resp = client.patch("/me", json={"tutorial_dismissed": False}, headers=headers)
    assert resp.json()["tutorial_dismissed_at"] is None


def test_updating_the_profile_leaves_the_tutorial_flag_alone(client, seeded):
    """Saving a display name must not silently re-arm a dismissed walkthrough."""
    headers = auth_headers("staff@example.org")
    client.patch("/me", json={"tutorial_dismissed": True}, headers=headers)
    resp = client.patch("/me", json={"display_name": "Renamed"}, headers=headers)
    assert resp.json()["tutorial_dismissed_at"] is not None


def test_a_lite_user_can_dismiss_their_own_tutorial(client, seeded):
    resp = client.patch("/me", json={"tutorial_dismissed": True}, headers=auth_headers("lite@example.org"))
    assert resp.status_code == 200
    assert resp.json()["tutorial_dismissed_at"] is not None


def test_get_me_returns_profile(client, seeded):
    resp = client.get("/me", headers=auth_headers("staff@example.org"))
    assert resp.status_code == 200
    body = resp.json()
    assert body["username"] == "staff"
    assert body["role"] == "staff"


def test_update_own_display_name(client, seeded):
    resp = client.patch("/me", json={"display_name": "Staffer"}, headers=auth_headers("staff@example.org"))
    assert resp.status_code == 200
    assert resp.json()["display_name"] == "Staffer"


def test_update_own_email(client, seeded):
    resp = client.patch("/me", json={"email": "New.Address@Example.org"}, headers=auth_headers("staff@example.org"))
    assert resp.status_code == 200
    assert resp.json()["email"] == "new.address@example.org"  # normalized lowercase


def test_clear_own_email(client, seeded):
    resp = client.patch("/me", json={"email": ""}, headers=auth_headers("staff@example.org"))
    assert resp.status_code == 200
    assert resp.json()["email"] is None


def test_cannot_update_email_to_one_already_in_use(client, seeded):
    # Refused with the neutral 422 every other bad address gets, never a 409
    # that tells the caller the address is registered (tests/test_tenancy_reads_and_merge_limits.py has the cross-clinic cases).
    resp = client.patch("/me", json={"email": "steward@example.org"}, headers=auth_headers("staff@example.org"))
    assert resp.status_code == 422
    assert resp.json() == {"detail": "That email address cannot be used for this account"}


def test_update_me_does_not_touch_username_or_role(client, seeded):
    staff = seeded["users"]["staff"]
    resp = client.patch("/me", json={"display_name": "Whatever"}, headers=auth_headers("staff@example.org"))
    assert resp.status_code == 200
    body = resp.json()
    assert body["username"] == staff.username
    assert body["role"] == "staff"


def test_update_me_ignores_role_and_org_even_when_sent(client, seeded):
    """PATCH /me has no field for role, org_id or username -- MeUpdate simply
    drops anything it doesn't declare. This is the test that would fail the
    moment someone "helpfully" adds one of those fields to MeUpdate."""
    staff = seeded["users"]["staff"]
    other_org = seeded["org"].id + "-nope"
    headers = auth_headers("staff@example.org")

    resp = client.patch(
        "/me",
        json={
            "display_name": "Still Staff",
            "role": "owner",
            "org_id": other_org,
            "username": "not-staff",
            "id": "some-other-id",
        },
        headers=headers,
    )
    assert resp.status_code == 200
    body = resp.json()
    assert body["role"] == "staff"
    assert body["username"] == staff.username
    assert body["id"] == staff.id
    assert body["display_name"] == "Still Staff"

    # And it's not just the response lying -- re-fetch confirms nothing moved.
    refetched = client.get("/me", headers=headers).json()
    assert refetched["role"] == "staff"
    assert refetched["username"] == staff.username


def test_ui_prefs_round_trips_through_patch_and_get(client, seeded):
    """A fresh account has no saved column picker state, and saving one
    survives a PATCH/GET round trip -- the mechanism the web app's column
    picker depends on to follow a user across devices."""
    headers = auth_headers("staff@example.org")
    assert client.get("/me", headers=headers).json()["ui_prefs"] is None

    prefs = {"search_columns": ["phone", "website", "last_verified"]}
    resp = client.patch("/me", json={"ui_prefs": prefs}, headers=headers)
    assert resp.status_code == 200
    assert resp.json()["ui_prefs"] == prefs

    assert client.get("/me", headers=headers).json()["ui_prefs"] == prefs


def test_ui_prefs_survives_an_unrelated_profile_update(client, seeded):
    """Saving a display name must not silently wipe a saved column selection --
    same omitted-vs-cleared rule as the tutorial flag and email."""
    headers = auth_headers("staff@example.org")
    prefs = {"search_columns": ["fax"]}
    client.patch("/me", json={"ui_prefs": prefs}, headers=headers)

    resp = client.patch("/me", json={"display_name": "Renamed Again"}, headers=headers)
    assert resp.status_code == 200
    assert resp.json()["ui_prefs"] == prefs


def test_two_ui_prefs_keys_do_not_clobber_each_other(client, seeded):
    """The grid saves two things here: the column picks and the grouping
    mode. Writing one has to leave the other alone, or toggling both in quick
    succession loses whichever landed first."""
    headers = auth_headers("staff@example.org")
    client.patch("/me", json={"ui_prefs": {"search_columns": ["fax"]}}, headers=headers)

    both = {"search_columns": ["fax"], "search_group_by": "practice"}
    resp = client.patch("/me", json={"ui_prefs": both}, headers=headers)
    assert resp.status_code == 200
    assert resp.json()["ui_prefs"] == both

    resp = client.patch("/me", json={"display_name": "Renamed"}, headers=headers)
    assert resp.json()["ui_prefs"] == both
    assert client.get("/me", headers=headers).json()["ui_prefs"]["search_group_by"] == "practice"


def test_ui_prefs_can_be_explicitly_cleared(client, seeded):
    headers = auth_headers("staff@example.org")
    client.patch("/me", json={"ui_prefs": {"search_columns": ["fax"]}}, headers=headers)

    resp = client.patch("/me", json={"ui_prefs": None}, headers=headers)
    assert resp.status_code == 200
    assert resp.json()["ui_prefs"] is None


def test_ui_prefs_ceiling_enforced(client, seeded):
    """Serialized length over the 4000-char ceiling is rejected -- a denial of
    service / storage control, matching the pattern already enforced on saved
    filters (MAX_SAVED_FILTER_CHARS)."""
    headers = auth_headers("staff@example.org")
    huge = {"search_columns": ["x" * 5000]}
    resp = client.patch("/me", json={"ui_prefs": huge}, headers=headers)
    assert resp.status_code == 422

    # And it was never written.
    assert client.get("/me", headers=headers).json()["ui_prefs"] is None


def test_me_reports_the_expiry_and_the_purpose_for_an_invited_guest(client, db_session, seeded):
    """An expiring Lite account: `expires_at` beside `org.purpose` (always
    "clinic"); it needs no second factor."""
    from datetime import datetime, timedelta, timezone

    from app.models import Organization, Role, User

    org = Organization(name="Synthetic me preview", slug="synthetic-me-preview")
    turn_on_specialty_links(org)
    db_session.add(org)
    db_session.flush()
    db_session.add(User(org_id=org.id, username="demo-me-card", email="me-card@example.org",
                        auth_email="me-card@example.org", role=Role.lite,
                        expires_at=datetime.now(timezone.utc) + timedelta(minutes=10)))
    db_session.commit()
    body = client.get("/me", headers=auth_headers("me-card@example.org")).json()
    assert "view_only" not in body
    assert body["expires_at"] is not None
    assert body["org"]["purpose"] == "clinic"
    assert body["mfa_required"] is False


def test_me_no_longer_sends_the_time_in_its_body(client, seeded):
    """The server's clock is not in the body of
    GET /me or of the PATCH answer -- it is the standard `Date` header
    (see the two tests below), which the web app's countdown reads. A per-request
    clock in the body made every /me answer differ from the last."""
    headers = auth_headers("staff@example.org")
    assert "server_time" not in client.get("/me", headers=headers).json()
    resp = client.patch("/me", json={"tutorial_dismissed": True}, headers=headers)
    assert resp.status_code == 200
    assert "server_time" not in resp.json()


def _card_account(db_session, email="ua-card@example.org"):
    from datetime import datetime, timedelta, timezone

    from app.models import Organization, Role, User

    org = Organization(name="Synthetic UA preview", slug="synthetic-ua-preview")
    turn_on_specialty_links(org)
    db_session.add(org)
    db_session.flush()
    db_session.add(User(org_id=org.id, username="demo-ua-card", email=email, auth_email=email,
                        role=Role.lite, display_name="Demo visitor",
                        expires_at=datetime.now(timezone.utc) + timedelta(minutes=10)))
    db_session.commit()
    return email


def test_me_answers_byte_for_byte_the_same_whoever_the_browser(client, db_session, seeded):
    """GET /me read 13
    times -- with no user agent, then with each of 12 others -- for an owner
    and for an expiring Lite guest. Every status and every body byte is identical."""
    from .test_ticket_filters_and_add_result import USER_AGENTS

    assert len(USER_AGENTS) == 12
    for email in ("owner@example.org", _card_account(db_session)):
        base = client.get("/me", headers=auth_headers(email))
        assert base.status_code == 200, base.text
        for agent in USER_AGENTS:
            resp = client.get("/me", headers={**auth_headers(email), "User-Agent": agent})
            assert resp.status_code == base.status_code, (email, agent)
            assert resp.content == base.content, (email, agent)


def test_the_date_header_is_readable_from_the_app(client, seeded):
    """A cross-origin fetch reads a response header only when CORS names it:
    `Date` is in `Access-Control-Expose-Headers`, beside the three it already
    exposed, on an ordinary request from the app's origin."""
    resp = client.get("/me", headers={**auth_headers("staff@example.org"), "Origin": "http://localhost:5173"})
    assert resp.status_code == 200
    exposed = {h.strip().lower() for h in resp.headers["access-control-expose-headers"].split(",")}
    assert {"date", "x-total-count", "x-total-site-count", "x-add-result"} <= exposed


def test_the_server_sends_a_date_header_on_every_answer():
    """The `Date` header itself comes from the server the API runs under
    (uvicorn, the start command), not from the app: the app must not
    set one of its own (uvicorn would then send two). Served for real on a
    free local port, lifespan off; an unknown address is enough -- the header
    is on every answer, and this one touches no database."""
    import threading
    import time
    import urllib.error
    import urllib.request
    from email.utils import parsedate_to_datetime
    from datetime import datetime, timedelta, timezone

    import uvicorn

    from app.main import app

    server = uvicorn.Server(uvicorn.Config(app, host="127.0.0.1", port=0, lifespan="off", log_level="error"))
    thread = threading.Thread(target=server.run, daemon=True)
    thread.start()
    try:
        deadline = time.monotonic() + 15
        while not server.started and time.monotonic() < deadline:
            time.sleep(0.05)
        assert server.started
        port = server.servers[0].sockets[0].getsockname()[1]
        try:
            urllib.request.urlopen(f"http://127.0.0.1:{port}/no-such-address", timeout=10)
            raise AssertionError("expected a 404")
        except urllib.error.HTTPError as err:
            dates = err.headers.get_all("Date")
    finally:
        server.should_exit = True
        thread.join(timeout=15)
    assert dates and len(dates) == 1
    at = parsedate_to_datetime(dates[0])
    assert abs(datetime.now(timezone.utc) - at) < timedelta(seconds=5)
