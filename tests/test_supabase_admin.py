"""app/supabase_admin.py: the Supabase Auth calls the admin command makes.

Every test here stubs the admin client at `httpx.request` -- the one choke
point `app.supabase_admin._request` calls through -- so nothing in this file
ever reaches a real Supabase project, whatever `SUPABASE_URL` happens to be
set to in the environment.
"""
import httpx
import pytest

from app import supabase_admin


def _response(status_code: int, payload: dict | None = None) -> httpx.Response:
    return httpx.Response(status_code, json=payload or {})


@pytest.fixture(autouse=True)
def _configured(monkeypatch):
    monkeypatch.setenv("SUPABASE_URL", "https://your-project-ref.supabase.co")
    monkeypatch.setenv("SUPABASE_SERVICE_ROLE_KEY", "stub-service-role-key")


def test_config_read_fresh_every_call_never_cached(monkeypatch):
    # No module-level constant holds the value -- changing the environment
    # between two calls changes what the very next call sees.
    monkeypatch.setenv("SUPABASE_URL", "https://one.example.test")
    assert supabase_admin._config()[0] == "https://one.example.test"
    monkeypatch.setenv("SUPABASE_URL", "https://two.example.test")
    assert supabase_admin._config()[0] == "https://two.example.test"


def test_refuses_to_run_with_no_configuration(monkeypatch):
    monkeypatch.delenv("SUPABASE_URL", raising=False)
    monkeypatch.delenv("SUPABASE_SERVICE_ROLE_KEY", raising=False)
    with pytest.raises(supabase_admin.SupabaseAdminNotConfigured):
        supabase_admin.send_recovery("person@example.org")
    with pytest.raises(supabase_admin.SupabaseAdminNotConfigured):
        supabase_admin.get_user("some-subject")


def test_get_user_returns_body(monkeypatch):
    monkeypatch.setattr(httpx, "request", lambda *a, **k: _response(200, {"id": "subj-1", "factors": []}))
    body = supabase_admin.get_user("subj-1")
    assert body["id"] == "subj-1"


def test_get_user_failure_raises(monkeypatch):
    monkeypatch.setattr(httpx, "request", lambda *a, **k: _response(404, {"msg": "not found"}))
    with pytest.raises(supabase_admin.SupabaseAdminError):
        supabase_admin.get_user("missing")


def test_clear_factors_removes_every_factor_and_counts_them(monkeypatch):
    calls = []

    def fake_request(method, url, **kwargs):
        calls.append((method, url))
        if method == "GET":
            return _response(200, {"factors": [{"id": "f1"}, {"id": "f2"}]})
        return _response(204, {})

    monkeypatch.setattr(httpx, "request", fake_request)
    removed = supabase_admin.clear_factors("subj-1")
    assert removed == 2
    deletes = [c for c in calls if c[0] == "DELETE"]
    assert len(deletes) == 2
    assert deletes[0][1].endswith("/factors/f1")
    assert deletes[1][1].endswith("/factors/f2")


def test_clear_factors_no_factors_removes_nothing(monkeypatch):
    monkeypatch.setattr(httpx, "request", lambda *a, **k: _response(200, {"factors": []}))
    assert supabase_admin.clear_factors("subj-1") == 0


def test_clear_factors_delete_failure_raises(monkeypatch):
    def fake_request(method, url, **kwargs):
        if method == "GET":
            return _response(200, {"factors": [{"id": "f1"}]})
        return _response(500, {"msg": "boom"})

    monkeypatch.setattr(httpx, "request", fake_request)
    with pytest.raises(supabase_admin.SupabaseAdminError):
        supabase_admin.clear_factors("subj-1")


def test_recovery_link_is_the_app_address_with_the_hashed_token(monkeypatch):
    body = {"action_link": "https://x/verify?t=live", "hashed_token": "h1"}
    monkeypatch.setattr(httpx, "request", lambda *a, **k: _response(200, body))
    assert supabase_admin.recovery_link("person@example.org", redirect_to="https://app.example.test/") == \
        "https://app.example.test/#setup_token=h1&type=recovery"
    nested = {"action_link": "https://x/verify?t=live", "properties": {"hashed_token": "h2"}}
    monkeypatch.setattr(httpx, "request", lambda *a, **k: _response(200, nested))
    assert supabase_admin.recovery_link("p@example.org", redirect_to="https://app.example.test") == \
        "https://app.example.test/#setup_token=h2&type=recovery"


def test_recovery_link_never_falls_back_to_the_action_link(monkeypatch):
    monkeypatch.setattr(httpx, "request", lambda *a, **k: _response(200, {"action_link": "https://x/verify?t=1"}))
    with pytest.raises(supabase_admin.SupabaseAdminError):
        supabase_admin.recovery_link("person@example.org", redirect_to="https://app.example.test")


def test_recovery_link_needs_an_app_address(monkeypatch):
    calls = []
    monkeypatch.setattr(httpx, "request", lambda *a, **k: calls.append(a) or _response(200, {"hashed_token": "h"}))
    with pytest.raises(supabase_admin.SupabaseAdminError):
        supabase_admin.recovery_link("person@example.org")
    assert calls == []


def test_recovery_link_missing_token_raises(monkeypatch):
    monkeypatch.setattr(httpx, "request", lambda *a, **k: _response(200, {}))
    with pytest.raises(supabase_admin.SupabaseAdminError):
        supabase_admin.recovery_link("person@example.org", redirect_to="https://app.example.test")


def test_network_failure_wrapped_in_supabase_admin_error(monkeypatch):
    def fake_request(*a, **k):
        raise httpx.ConnectError("no route to host")

    monkeypatch.setattr(httpx, "request", fake_request)
    with pytest.raises(supabase_admin.SupabaseAdminError):
        supabase_admin.get_user("subj-1")


def test_invite_posts_the_address_and_returns_the_new_id(monkeypatch):
    calls = []

    def fake_request(method, url, **kwargs):
        calls.append((method, url, kwargs.get("json")))
        return _response(200, {"id": "new-subject"})

    monkeypatch.setattr(httpx, "request", fake_request)
    assert supabase_admin.invite_user("person@example.org", redirect_to="https://app.example.org") == "new-subject"
    assert calls == [("POST", "https://your-project-ref.supabase.co/auth/v1/invite",
                      {"email": "person@example.org", "redirect_to": "https://app.example.org"})]


def test_invite_reads_a_nested_id_and_refuses_an_error(monkeypatch):
    monkeypatch.setattr(httpx, "request", lambda *a, **k: _response(200, {"user": {"id": "nested"}}))
    assert supabase_admin.invite_user("person@example.org") == "nested"
    monkeypatch.setattr(httpx, "request", lambda *a, **k: _response(422, {"msg": "already registered"}))
    with pytest.raises(supabase_admin.SupabaseAdminError, match="already registered"):
        supabase_admin.invite_user("person@example.org")


def test_send_recovery_uses_the_providers_own_flow(monkeypatch):
    calls = []

    def fake_request(method, url, **kwargs):
        calls.append((method, url, kwargs.get("json")))
        return _response(200, {})

    monkeypatch.setattr(httpx, "request", fake_request)
    assert supabase_admin.send_recovery("person@example.org") is None
    assert calls == [("POST", "https://your-project-ref.supabase.co/auth/v1/recover", {"email": "person@example.org"})]


def test_send_recovery_failure_raises_without_the_key(monkeypatch):
    monkeypatch.setattr(httpx, "request", lambda *a, **k: _response(429, {"msg": "rate limited"}))
    with pytest.raises(supabase_admin.SupabaseAdminError) as caught:
        supabase_admin.send_recovery("person@example.org")
    assert "rate limited" in str(caught.value) and "stub-service-role-key" not in str(caught.value)
