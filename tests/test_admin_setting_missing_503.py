"""A missing sign-in admin setting is "not available" (503), never a
server fault (500). An installation without the setting answers 503 on every admin call."""
import pytest
from fastapi import HTTPException

from ._auth_providers import dev_sign_in_supabase_accounts
from app import auth_provider
from app.routers import users as users_module

from .conftest import auth_headers

TEXT = "Supabase admin credentials are not configured on the server"


@pytest.fixture()
def not_configured(monkeypatch):
    dev_sign_in_supabase_accounts(monkeypatch, url=None, service_key=None)


@pytest.mark.parametrize("call", [
    lambda: auth_provider.current().reset_factors("some-subject"),
    lambda: auth_provider.current().invite_account("someone@example.org"),
    lambda: auth_provider.current().provision("someone@example.org", "password"),
])
def test_each_admin_call_answers_503_when_the_setting_is_missing(not_configured, call):
    with pytest.raises(HTTPException) as caught:
        call()
    assert caught.value.status_code == 503
    assert caught.value.detail == TEXT


def test_adding_a_person_without_the_setting_answers_503_and_adds_nobody(client, seeded, not_configured):
    owner = auth_headers("owner@example.org")
    before = len(client.get("/users", headers=owner).json())
    resp = client.post("/users", json={"username": "newperson", "role": "staff"}, headers=owner)
    assert resp.status_code == 503, resp.text
    assert len(client.get("/users", headers=owner).json()) == before
