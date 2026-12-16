"""Cache headers on every response (ZAP rule 10015), one uniform 404 for
trailing-slash addresses (10104), and query-parameter names that do not look
like secrets (10024).

All three cache tokens go on every response kind. The old parameter names stay
accepted but hidden; the new name wins when both are sent; `app.openapi()`
carries no query parameter whose name contains one of the flagged substrings.
"""
import pytest
from starlette.routing import Route

from app.main import app

from .conftest import auth_headers


CACHE_CONTROL = "no-cache, no-store, must-revalidate"


def _assert_no_cache(resp):
    cc = {t.strip() for t in resp.headers["cache-control"].split(",")}
    assert {"no-cache", "no-store", "must-revalidate"} <= cc, resp.headers["cache-control"]
    assert resp.headers["cache-control"] == CACHE_CONTROL
    assert resp.headers["pragma"] == "no-cache"
    assert resp.headers["expires"] == "0"


# --- 10015: every response, every kind ---------------------------------------


def test_a_200_carries_all_three_cache_headers(client, seeded):
    resp = client.get("/health")
    assert resp.status_code == 200
    _assert_no_cache(resp)


def test_a_401_or_403_carries_all_three_cache_headers(client, seeded):
    anon = client.get("/offices")
    assert anon.status_code in (401, 403)
    _assert_no_cache(anon)

    forbidden = client.get("/logs", headers=auth_headers("staff@example.org"))
    assert forbidden.status_code == 403
    _assert_no_cache(forbidden)


def test_a_404_carries_all_three_cache_headers(client, seeded):
    resp = client.get("/no-such-address-here")
    assert resp.status_code == 404
    _assert_no_cache(resp)


def test_a_422_carries_all_three_cache_headers(client, seeded):
    resp = client.get("/logs", params={"days": 0}, headers=auth_headers("owner@example.org"))
    assert resp.status_code == 422
    _assert_no_cache(resp)


def test_the_offices_routes_carry_all_three_cache_headers(client, seeded):
    listing = client.get("/offices", headers=auth_headers("staff@example.org"))
    assert listing.status_code == 200
    _assert_no_cache(listing)

    one = client.get(f"/offices/{seeded['offices']['cardio_pdvc'].id}", headers=auth_headers("staff@example.org"))
    assert one.status_code == 200
    _assert_no_cache(one)

    missing = client.get("/offices/999999", headers=auth_headers("staff@example.org"))
    assert missing.status_code == 404
    _assert_no_cache(missing)


def test_the_unhandled_error_backstop_carries_all_three_cache_headers(client, seeded):
    async def _boom(request):
        raise RuntimeError("boom")

    route = Route("/__test_zero_headers_boom__", _boom, methods=["GET"])
    client.app.router.routes.append(route)
    try:
        resp = client.get("/__test_zero_headers_boom__")
    finally:
        client.app.router.routes.remove(route)
    assert resp.status_code == 500
    _assert_no_cache(resp)


# --- 10104: one uniform 404 for a trailing slash ------------------------------


@pytest.mark.parametrize("path", ["/snapshots/", "/saved-filters/"])
def test_a_trailing_slash_answers_the_same_404_whatever_the_user_agent(client, seeded, path):
    first = client.get(path, headers={"User-Agent": "Mozilla/5.0 (X11; Linux x86_64) Firefox/120.0"},
                       follow_redirects=False)
    second = client.get(path, headers={"User-Agent": "ZAP-scanner/2.15 (different agent)"},
                        follow_redirects=False)
    assert first.status_code == 404
    assert second.status_code == 404
    assert first.json() == second.json()
    assert "location" not in first.headers and "location" not in second.headers


def test_the_slashless_addresses_still_answer(client, seeded):
    assert client.get("/snapshots", headers=auth_headers("owner@example.org")).status_code == 200
    assert client.get("/saved-filters", headers=auth_headers("staff@example.org")).status_code == 200


def test_the_app_does_not_redirect_slashes():
    assert app.router.redirect_slashes is False


# --- 10024: parameter names ---------------------------------------------------

FLAGGED = ("user", "session", "token", "pass", "pwd", "ticket")


def test_openapi_has_no_query_parameter_whose_name_looks_sensitive():
    offenders = []
    for path, ops in app.openapi()["paths"].items():
        for method, op in ops.items():
            if not isinstance(op, dict):
                continue
            for param in op.get("parameters", []):
                if param.get("in") == "query" and any(s in param["name"].lower() for s in FLAGGED):
                    offenders.append((method.upper(), path, param["name"]))
    assert offenders == []


def test_the_renamed_parameters_are_documented_under_their_new_names():
    paths = app.openapi()["paths"]

    def names(path, method="get"):
        return {p["name"] for p in paths[path][method].get("parameters", []) if p["in"] == "query"}

    assert "person" in names("/logs")
    # A POST; the same query parameters.
    assert "person" in names("/logs/export", "post")


def _seed_events(db_session, seeded):
    """Two log rows, one for the staff user and one for the steward (rows written straight to the table)."""
    from app.models import UsageEvent

    org_id = seeded["org"].id
    for who in ("staff", "steward"):
        db_session.add(UsageEvent(org_id=org_id, user_id=seeded["users"][who].id, event_type="search", details={}))
    db_session.commit()


def test_logs_old_and_new_names_give_the_same_result(client, db_session, seeded):
    _seed_events(db_session, seeded)
    staff_id = seeded["users"]["staff"].id
    owner = auth_headers("owner@example.org")
    new = client.get("/logs", params={"person": staff_id}, headers=owner)
    old = client.get("/logs", params={"user_id": staff_id}, headers=owner)
    assert new.status_code == old.status_code == 200
    assert new.json()["total"] == old.json()["total"] == 1
    assert [r["id"] for r in new.json()["rows"]] == [r["id"] for r in old.json()["rows"]]


def test_logs_new_name_wins_when_both_are_sent(client, db_session, seeded):
    _seed_events(db_session, seeded)
    staff_id = seeded["users"]["staff"].id
    steward_id = seeded["users"]["steward"].id
    resp = client.get("/logs", params={"person": staff_id, "user_id": steward_id},
                      headers=auth_headers("owner@example.org"))
    assert resp.status_code == 200
    assert {r["user_email"] for r in resp.json()["rows"]} == {"staff@example.org"}


def test_logs_malformed_ids_are_422_under_both_names(client, seeded):
    owner = auth_headers("owner@example.org")
    assert client.get("/logs", params={"person": "not-a-uuid"}, headers=owner).status_code == 422
    assert client.get("/logs", params={"user_id": "not-a-uuid"}, headers=owner).status_code == 422


def test_logs_export_old_and_new_names_give_the_same_result(client, db_session, seeded):
    _seed_events(db_session, seeded)
    staff_id = seeded["users"]["staff"].id
    owner = auth_headers("owner@example.org")
    new = client.post("/logs/export", params={"person": staff_id}, headers=owner)
    old = client.post("/logs/export", params={"user_id": staff_id}, headers=owner)
    assert new.status_code == old.status_code == 200
    assert new.text == old.text
    assert "staff@example.org" in new.text and "steward@example.org" not in new.text


def test_logs_export_new_name_wins_when_both_are_sent(client, db_session, seeded):
    _seed_events(db_session, seeded)
    staff_id = seeded["users"]["staff"].id
    steward_id = seeded["users"]["steward"].id
    resp = client.post("/logs/export", params={"person": staff_id, "user_id": steward_id},
                      headers=auth_headers("owner@example.org"))
    assert "staff@example.org" in resp.text and "steward@example.org" not in resp.text


def test_the_renamed_parameter_names_are_listed():
    """The full list of renamed query parameters.
    Nothing else in the API carried a flagged substring (the openapi test above
    would fail if anything did)."""
    renamed = {
        ("GET", "/logs"): ("user_id", "person"),
        ("POST", "/logs/export"): ("user_id", "person"),  # a POST
    }
    paths = app.openapi()["paths"]
    for (method, path), (old, new) in renamed.items():
        names = {p["name"] for p in paths[path][method.lower()].get("parameters", []) if p["in"] == "query"}
        assert new in names and old not in names, (method, path)
