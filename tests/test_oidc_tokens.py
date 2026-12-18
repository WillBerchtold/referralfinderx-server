"""The OpenID Connect provider's token check (app/auth_provider/oidc.py) and its
settings, against a fake issuer in this process (tests/_fake_issuer.py).

Every refusal a token can meet: wrong signature, algorithm swap, `none`,
issuer, audience (Microsoft Graph's included), client, tenant, scope, app-only,
expired, not yet valid, an ID token, a guest, a missing second step, key
rotation, an unreachable issuer. And every refusal at startup: Entra's shared
endpoints, weak algorithms, missing settings.
"""
from __future__ import annotations

import os
import subprocess
import sys
import time
from pathlib import Path

import jwt
import pytest
from cryptography.hazmat.primitives import serialization
from fastapi import HTTPException

from app.auth_provider import ProviderConfigError, select_provider
from app.auth_provider.oidc import OidcProvider, OidcSettings

from ._fake_issuer import (
    API_ID,
    BASE_ENV,
    CLIENT_ID,
    DROP,
    FRONTEND,
    GRAPH,
    ISSUER,
    OTHER_TENANT,
    TENANT,
    FakeIssuer,
    provider_for,
    unsigned,
)

ROOT = Path(__file__).resolve().parent.parent
OID = "0a0a0a0a-1b1b-4c2c-8d3d-4e4e4e4e4e4e"
EMAIL = "pat.example@eastside.example.org"


@pytest.fixture()
def issuer():
    return FakeIssuer()


@pytest.fixture()
def provider(issuer):
    return provider_for(issuer)


def _refused(provider, token, status=401):
    with pytest.raises(HTTPException) as caught:
        provider.verify_token(token)
    assert caught.value.status_code == status
    return caught.value.detail


# --- what is accepted -----------------------------------------------------------------------------------------------

def test_a_well_formed_access_token_is_accepted_and_names_tenant_and_object_id(issuer, provider):
    claims = provider.verify_token(issuer.token(OID, EMAIL))
    identity = provider.identity_from_claims(claims)
    assert identity.subject == f"entra:{TENANT}:{OID}"
    assert identity.email == EMAIL
    assert identity.aal == "aal2" and identity.session_id == f"oidc:sid-{OID}:{claims['auth_time']}"
    assert identity.signed_in_at.timestamp() == claims["auth_time"]
    assert identity.methods == ()  # never read as an outside identity provider's sign-in


def test_the_identifier_ignores_the_address_and_the_pairwise_sub(issuer, provider):
    one = provider.identity_from_claims(provider.verify_token(issuer.token(OID, EMAIL)))
    two = provider.identity_from_claims(provider.verify_token(
        issuer.token(OID, "renamed@eastside.example.org", sub="another-pairwise-value")))
    assert one.subject == two.subject


# --- signature and algorithm --------------------------------------------------------------------------------------

def test_a_wrong_signature_is_refused(issuer, provider):
    other = FakeIssuer()
    forged = jwt.encode(issuer.claims(OID, EMAIL), other.keys[other.current], algorithm="RS256",
                        headers={"kid": issuer.current})
    assert _refused(provider, forged) == "Invalid or expired token"


def test_a_tampered_payload_is_refused(issuer, provider):
    head, _, sig = issuer.token(OID, EMAIL).split(".")
    body = unsigned(issuer.claims(OID, EMAIL, oid="ffffffff-ffff-4fff-8fff-ffffffffffff"), {}).split(".")[1]
    _refused(provider, f"{head}.{body}.{sig}")


def test_the_algorithm_swap_to_a_shared_secret_is_refused(issuer, provider):
    public_pem = issuer.keys[issuer.current].public_key().public_bytes(
        serialization.Encoding.PEM, serialization.PublicFormat.SubjectPublicKeyInfo)
    header = {"alg": "HS256", "typ": "JWT", "kid": issuer.current}
    import base64  # noqa: E401
    import hashlib
    import hmac
    import json
    def part(obj):
        return base64.urlsafe_b64encode(json.dumps(obj).encode()).rstrip(b"=").decode()
    signing_input = f"{part(header)}.{part(issuer.claims(OID, EMAIL))}"
    mac = hmac.new(public_pem, signing_input.encode(), hashlib.sha256).digest()
    forged = signing_input + "." + base64.urlsafe_b64encode(mac).rstrip(b"=").decode()
    _refused(provider, forged)


def test_alg_none_is_refused(issuer, provider):
    _refused(provider, unsigned(issuer.claims(OID, EMAIL), {"alg": "none", "typ": "JWT", "kid": issuer.current}))
    _refused(provider, unsigned(issuer.claims(OID, EMAIL), {"alg": "None", "kid": issuer.current}))


def test_an_algorithm_off_the_allow_list_is_refused_even_with_a_real_key(issuer, provider):
    kid = issuer.add_ec_key()
    _refused(provider, issuer.sign(issuer.claims(OID, EMAIL), kid=kid, alg="ES256"))
    # Allowed by the setting, the same token passes.
    assert provider_for(issuer, OIDC_ALGORITHMS="RS256,ES256").verify_token(
        issuer.sign(issuer.claims(OID, EMAIL), kid=kid, alg="ES256"))


def test_a_critical_header_or_an_odd_type_is_refused(issuer, provider):
    _refused(provider, issuer.sign(issuer.claims(OID, EMAIL), headers={"typ": "id_token+jwt"}))
    _refused(provider, issuer.sign(issuer.claims(OID, EMAIL), headers={"crit": ["exp"], "exp": 1}))


# --- issuer, audience, client, tenant, scope ----------------------------------------------------------------------

@pytest.mark.parametrize("claim, value", [
    ("iss", f"https://login.microsoftonline.com/{OTHER_TENANT}/v2.0"),
    ("iss", ISSUER + "/"),
    ("iss", f"https://sts.windows.net/{TENANT}/"),
    ("aud", GRAPH),
    ("aud", "https://graph.microsoft.com"),
    ("aud", CLIENT_ID),
    ("aud", [API_ID, GRAPH]),
    ("azp", "bbbbbbbb-bbbb-4bbb-8bbb-bbbbbbbbbbbb"),
    ("azp", DROP),
    ("tid", OTHER_TENANT),
    ("tid", DROP),
    ("oid", DROP),
    ("ver", "1.0"),
    ("scp", "User.Read"),
    ("scp", DROP),
    ("sub", CLIENT_ID),
])
def test_a_token_for_someone_or_something_else_is_refused(issuer, provider, claim, value):
    _refused(provider, issuer.token(OID, EMAIL, **{claim: value}))


def test_an_app_only_token_is_refused(issuer, provider):
    _refused(provider, issuer.token(OID, EMAIL, scp=DROP, roles=["Directory.Read.All"], idtyp="app"))
    _refused(provider, issuer.token(OID, EMAIL, idtyp="app"))


def test_a_microsoft_graph_token_is_refused(issuer, provider):
    # Graph's own tokens carry a header nonce and Graph's audience: never this API's.
    _refused(provider, issuer.sign(issuer.claims(OID, EMAIL, aud=GRAPH, scp="User.Read"),
                                   headers={"nonce": "graph-header-nonce"}))


def test_an_id_token_used_as_an_access_token_is_refused(issuer):
    # The hardest case: one registration for both, so the ID token's audience IS the configured one.
    same = provider_for(issuer, OIDC_AUDIENCE=CLIENT_ID)
    id_token = issuer.token(OID, EMAIL, aud=CLIENT_ID, nonce="n-0S6_WzA2Mj", scp=DROP)
    _refused(same, id_token)
    _refused(same, issuer.token(OID, EMAIL, aud=CLIENT_ID, nonce="n-0S6_WzA2Mj"))
    _refused(same, issuer.token(OID, EMAIL, aud=CLIENT_ID, at_hash="77QmUPtjPfzWtF2AnpK9RQ"))


# --- times ---------------------------------------------------------------------------------------------------------

def test_an_expired_token_is_refused(issuer, provider):
    now = int(time.time())
    _refused(provider, issuer.token(OID, EMAIL, iat=now - 7200, nbf=now - 7200, exp=now - 3600))


def test_a_token_not_yet_valid_is_refused(issuer, provider):
    now = int(time.time())
    _refused(provider, issuer.token(OID, EMAIL, nbf=now + 600))


@pytest.mark.parametrize("claim", ["exp", "iat", "nbf"])
def test_a_token_without_its_times_is_refused(issuer, provider, claim):
    _refused(provider, issuer.token(OID, EMAIL, **{claim: DROP}))


# --- the second step and guests -------------------------------------------------------------------------------------

def test_a_token_without_the_second_step_is_refused(issuer, provider):
    assert _refused(provider, issuer.token(OID, EMAIL, amr=["pwd"]), 403) == "second_step_required"
    assert _refused(provider, issuer.token(OID, EMAIL, amr=DROP), 403) == "second_step_required"
    # "Windows or a second step" proves nothing.
    assert _refused(provider, issuer.token(OID, EMAIL, amr=["wiaormfa"]), 403) == "second_step_required"
    assert provider.verify_token(issuer.token(OID, EMAIL, amr=["pwd", "ngcmfa"]))


def test_the_installation_may_say_its_identity_system_requires_the_second_step(issuer):
    at_provider = provider_for(issuer, OIDC_SECOND_STEP="provider")
    assert at_provider.verify_token(issuer.token(OID, EMAIL, amr=["pwd"]))


def test_a_guest_account_is_refused_unless_allowed(issuer, provider):
    guest = issuer.token(OID, EMAIL, idp="https://sts.windows.net/" + OTHER_TENANT + "/")
    assert _refused(provider, guest, 403) == "guest_account_refused"
    assert _refused(provider, issuer.token(OID, EMAIL, acct=1), 403) == "guest_account_refused"
    assert provider_for(issuer, OIDC_ALLOW_GUESTS="1").verify_token(guest)


# --- keys --------------------------------------------------------------------------------------------------------

def test_a_rotated_key_is_picked_up_from_the_published_set(issuer, provider):
    assert provider.verify_token(issuer.token(OID, EMAIL))
    issuer.rotate()
    provider.jwks._last_attempt -= 61  # a minute on: the cache refetches at most once a minute
    assert provider.verify_token(issuer.token(OID, EMAIL))


def test_a_key_the_issuer_no_longer_publishes_is_refused_after_the_set_is_refreshed(issuer, provider):
    old = issuer.current
    old_token = issuer.token(OID, EMAIL)
    assert provider.verify_token(old_token)
    issuer.rotate(drop_old=True)
    provider.jwks._loaded_at -= 2 * 3600  # the cached set has run out
    provider.jwks._last_attempt = None
    _refused(provider, issuer.sign(issuer.claims(OID, EMAIL), kid=old) if old in issuer.keys else old_token)


def test_an_unknown_key_id_does_not_refetch_on_every_request(issuer, provider):
    provider.verify_token(issuer.token(OID, EMAIL))
    before = issuer.fetches
    stranger = FakeIssuer()
    for _ in range(5):
        _refused(provider, jwt.encode(issuer.claims(OID, EMAIL), stranger.keys[stranger.current], algorithm="RS256",
                                      headers={"kid": "made-up"}))
    assert issuer.fetches - before <= 1


def test_an_unreachable_issuer_refuses_sign_in_and_says_so(issuer, provider):
    issuer.reachable = False
    assert _refused(provider, issuer.token(OID, EMAIL), 503) == "sign_in_service_unreachable"


def test_a_discovery_document_naming_another_issuer_is_not_trusted(issuer, provider):
    issuer.discovery_issuer = f"https://login.microsoftonline.com/{OTHER_TENANT}/v2.0"
    assert _refused(provider, issuer.token(OID, EMAIL), 503) == "sign_in_service_unreachable"


def test_a_discovery_document_with_a_plain_http_key_address_is_not_trusted():
    issuer = FakeIssuer(jwks_uri=f"http://keys.example.test/{TENANT}/keys")
    assert _refused(provider_for(issuer), issuer.token(OID, EMAIL), 503) == "sign_in_service_unreachable"


# --- settings ------------------------------------------------------------------------------------------------------

@pytest.mark.parametrize("change, words", [
    ({"OIDC_ISSUER": "https://login.microsoftonline.com/common/v2.0"}, "shared 'common'"),
    ({"OIDC_ISSUER": "https://login.microsoftonline.com/organizations/v2.0"}, "shared 'organizations'"),
    ({"OIDC_ISSUER": "https://login.microsoftonline.com/consumers/v2.0"}, "shared 'consumers'"),
    ({"OIDC_ISSUER": "https://login.microsoftonline.com/9188040d-6c67-4c5b-b112-36a304b66dad/v2.0"},
     "personal Microsoft accounts"),
    ({"OIDC_ISSUER": "https://login.microsoftonline.com/eastside.example.org/v2.0"}, "by its id"),
    ({"OIDC_ISSUER": f"https://login.microsoftonline.com/{TENANT}/"}, "v2.0 issuer"),
    ({"OIDC_ISSUER": f"http://login.microsoftonline.com/{TENANT}/v2.0"}, "https"),
    ({"OIDC_ISSUER": "http://localhost:9000"}, "https"),  # plain http to localhost only in development
    ({"OIDC_ISSUER": None}, "needs OIDC_ISSUER"),
    ({"OIDC_CLIENT_ID": None}, "needs OIDC_CLIENT_ID"),
    ({"OIDC_AUDIENCE": None}, "needs OIDC_AUDIENCE"),
    ({"OIDC_SCOPE": None}, "needs OIDC_SCOPE"),
    ({"OIDC_SCOPE": "openid profile"}, "needs OIDC_SCOPE"),
    ({"OIDC_SECOND_STEP": None}, "needs OIDC_SECOND_STEP"),
    ({"OIDC_SECOND_STEP": "off"}, "needs OIDC_SECOND_STEP"),
    ({"OIDC_ALGORITHMS": "HS256"}, "only asymmetric"),
    ({"OIDC_ALGORITHMS": "RS256,none"}, "only asymmetric"),
    ({"OIDC_ALGORITHMS": " , "}, "only asymmetric"),
    ({"OIDC_EMAIL_CLAIM": "name"}, "OIDC_EMAIL_CLAIM"),
    ({"OIDC_ALLOW_GUESTS": "yes"}, "OIDC_ALLOW_GUESTS"),
    ({"OIDC_SETUP_LINK_HOURS": "0"}, "OIDC_SETUP_LINK_HOURS"),
    ({"OIDC_SETUP_LINK_HOURS": "1000"}, "OIDC_SETUP_LINK_HOURS"),
    ({"FRONTEND_URL": None}, "needs FRONTEND_URL"),
])
def test_a_missing_or_weak_setting_is_refused(change, words):
    environ = {k: v for k, v in {**BASE_ENV, **change}.items() if v is not None}
    with pytest.raises(ProviderConfigError, match=words):
        select_provider(environ)


def test_the_provider_is_chosen_by_name_only_and_alone():
    assert isinstance(select_provider(BASE_ENV), OidcProvider)
    with pytest.raises(ProviderConfigError, match="unset the Supabase settings"):
        select_provider({**BASE_ENV, "SUPABASE_URL": "https://signin.example.test"})
    with pytest.raises(ProviderConfigError, match="AUTH_DEV_MODE"):
        select_provider({**BASE_ENV, "AUTH_DEV_MODE": "1"})
    # OIDC settings alone choose nothing.
    with pytest.raises(ProviderConfigError, match="No sign-in provider"):
        select_provider({k: v for k, v in BASE_ENV.items() if k != "AUTH_PROVIDER"})
    # The development sign-in never runs beside an identity system's settings.
    with pytest.raises(ProviderConfigError, match="OIDC_ISSUER"):
        select_provider({"DATABASE_URL": "sqlite:///local.db", "APP_ENV": "development", "AUTH_DEV_MODE": "1",
                         "OIDC_ISSUER": ISSUER})


def test_a_local_issuer_over_plain_http_is_allowed_on_a_development_machine_only():
    local = {**BASE_ENV, "OIDC_ISSUER": "http://localhost:9000", "FRONTEND_URL": "http://localhost:5173",
             "APP_ENV": "development"}
    assert OidcSettings(local).tenant is None
    with pytest.raises(ProviderConfigError, match="https"):
        OidcSettings({**local, "APP_ENV": "production"})


def test_the_scope_setting_takes_the_full_or_the_bare_name():
    assert OidcSettings(BASE_ENV).scope == "access_as_user"
    assert OidcSettings({**BASE_ENV, "OIDC_SCOPE": "access_as_user"}).scope == "access_as_user"


def _boot(tmp_path, **settings):
    keep = {k: v for k, v in os.environ.items()
            if not (k.startswith("OIDC_") or k.startswith("SUPABASE_") or k in ("AUTH_PROVIDER", "AUTH_DEV_MODE",
                                                                                 "FRONTEND_URL", "APP_ENV"))}
    env = {**keep, **BASE_ENV, "DATABASE_URL": f"sqlite:///{tmp_path}/boot.db", **settings}
    env = {k: v for k, v in env.items() if v is not None}
    return subprocess.run([sys.executable, "-c", "import app.auth"], cwd=ROOT, env=env, capture_output=True,
                          text=True, timeout=120)


def test_the_api_refuses_to_start_on_a_weak_setting_and_starts_on_good_ones(tmp_path):
    refused = _boot(tmp_path, OIDC_ISSUER="https://login.microsoftonline.com/common/v2.0")
    assert refused.returncode != 0 and "Refusing to start" in refused.stderr and "common" in refused.stderr
    refused = _boot(tmp_path, OIDC_SECOND_STEP=None)
    assert refused.returncode != 0 and "OIDC_SECOND_STEP" in refused.stderr
    started = _boot(tmp_path)
    assert started.returncode == 0, started.stderr


def test_the_frontend_address_names_where_setup_links_open():
    assert OidcSettings(BASE_ENV).frontend_url == FRONTEND
