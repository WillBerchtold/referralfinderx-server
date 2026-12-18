from unittest.mock import MagicMock, patch

import httpx

from app.routers import users as users_module

from ._auth_providers import dev_sign_in_supabase_accounts
from .conftest import auth_headers


def _fake_response(status_code, json_body=None, text=""):
    resp = MagicMock()
    resp.status_code = status_code
    resp.json.return_value = json_body or {}
    resp.text = text
    return resp


def test_only_owner_can_list_users(client, seeded):
    assert client.get("/users", headers=auth_headers("staff@example.org")).status_code == 403
    assert client.get("/users", headers=auth_headers("steward@example.org")).status_code == 403
    resp = client.get("/users", headers=auth_headers("owner@example.org"))
    assert resp.status_code == 200
    assert {u["username"] for u in resp.json()} == {"lite", "staff", "steward", "owner"}


def test_owner_can_create_user(client, seeded):
    resp = client.post(
        "/users", json={"username": "NewPerson", "display_name": "New Person", "role": "staff"},
        headers=auth_headers("owner@example.org"),
    )
    assert resp.status_code == 201
    body = resp.json()
    assert body["username"] == "newperson"  # normalized lowercase
    assert body["role"] == "staff"
    assert body["email"] is None


def test_create_user_rejects_username_with_at_symbol(client, seeded):
    resp = client.post(
        "/users", json={"username": "person@example.org", "role": "staff"},
        headers=auth_headers("owner@example.org"),
    )
    assert resp.status_code == 422


def test_create_user_duplicate_username_conflicts(client, seeded):
    resp = client.post(
        "/users", json={"username": "staff", "role": "staff"},
        headers=auth_headers("owner@example.org"),
    )
    assert resp.status_code == 409


def test_owner_can_change_another_users_role(client, seeded):
    staff_id = seeded["users"]["staff"].id
    resp = client.patch(f"/users/{staff_id}", json={"role": "steward"}, headers=auth_headers("owner@example.org"))
    assert resp.status_code == 200
    assert resp.json()["role"] == "steward"


def test_owner_cannot_change_own_role(client, seeded):
    owner_id = seeded["users"]["owner"].id
    resp = client.patch(f"/users/{owner_id}", json={"role": "staff"}, headers=auth_headers("owner@example.org"))
    assert resp.status_code == 400


def test_owner_can_update_own_display_name(client, seeded):
    owner_id = seeded["users"]["owner"].id
    resp = client.patch(f"/users/{owner_id}", json={"display_name": "New Name"}, headers=auth_headers("owner@example.org"))
    assert resp.status_code == 200
    assert resp.json()["display_name"] == "New Name"


def test_owner_can_exclude_and_reinstate_a_user_in_analytics(client, seeded):
    staff_id = seeded["users"]["staff"].id
    assert client.get("/users", headers=auth_headers("owner@example.org")).json()[0]["analytics_excluded"] is False

    resp = client.patch(f"/users/{staff_id}", json={"analytics_excluded": True},
                        headers=auth_headers("owner@example.org"))
    assert resp.status_code == 200
    assert resp.json()["analytics_excluded"] is True

    # Reversible by design -- nothing was destroyed to hide them.
    resp = client.patch(f"/users/{staff_id}", json={"analytics_excluded": False},
                        headers=auth_headers("owner@example.org"))
    assert resp.json()["analytics_excluded"] is False


def test_owner_can_exclude_themselves_from_analytics(client, seeded):
    """Allowed on purpose: a Master's own setup and testing traffic is exactly
    the noise this exists to remove, and the flag grants and guards nothing."""
    owner_id = seeded["users"]["owner"].id
    resp = client.patch(f"/users/{owner_id}", json={"analytics_excluded": True},
                        headers=auth_headers("owner@example.org"))
    assert resp.status_code == 200
    assert resp.json()["analytics_excluded"] is True


def test_changing_role_does_not_disturb_the_analytics_exclusion(client, seeded, db_session):
    staff_id = seeded["users"]["staff"].id
    seeded["users"]["staff"].analytics_excluded = True
    db_session.commit()

    resp = client.patch(f"/users/{staff_id}", json={"role": "steward"}, headers=auth_headers("owner@example.org"))
    assert resp.json()["role"] == "steward"
    assert resp.json()["analytics_excluded"] is True


def test_non_owner_cannot_exclude_a_user_from_analytics(client, seeded):
    staff_id = seeded["users"]["staff"].id
    resp = client.patch(f"/users/{staff_id}", json={"analytics_excluded": True},
                        headers=auth_headers("steward@example.org"))
    assert resp.status_code == 403


def test_owner_cannot_delete_self(client, seeded):
    owner_id = seeded["users"]["owner"].id
    resp = client.delete(f"/users/{owner_id}", headers=auth_headers("owner@example.org"))
    assert resp.status_code == 400


def test_owner_can_delete_another_user(client, seeded):
    staff_id = seeded["users"]["staff"].id
    resp = client.delete(f"/users/{staff_id}", headers=auth_headers("owner@example.org"))
    assert resp.status_code == 204
    remaining = client.get("/users", headers=auth_headers("owner@example.org")).json()
    assert staff_id not in [u["id"] for u in remaining]


def test_delete_user_best_effort_removes_supabase_account(client, seeded, monkeypatch):
    """Deleting a user also tries to remove the linked Supabase Auth account
    (looked up via its synthetic auth email since these seeded users have no
    auth_subject captured) so re-adding them later starts clean."""
    dev_sign_in_supabase_accounts(monkeypatch, url="https://your-project-ref.supabase.co", service_key="service-role-key")
    staff = seeded["users"]["staff"]

    found_user = _fake_response(200, {"id": "existing-id-789"})
    with patch.object(httpx, "post", return_value=found_user), \
         patch.object(httpx, "delete", return_value=_fake_response(200)) as mock_delete:
        resp = client.delete(f"/users/{staff.id}", headers=auth_headers("owner@example.org"))
    assert resp.status_code == 204
    mock_delete.assert_called_once()
    args, kwargs = mock_delete.call_args
    assert args[0] == "https://your-project-ref.supabase.co/auth/v1/admin/users/existing-id-789"


def test_delete_user_succeeds_even_if_supabase_cleanup_fails(client, seeded, monkeypatch):
    dev_sign_in_supabase_accounts(monkeypatch, url="https://your-project-ref.supabase.co", service_key="service-role-key")
    staff = seeded["users"]["staff"]

    with patch.object(httpx, "post", side_effect=httpx.HTTPError("down")):
        resp = client.delete(f"/users/{staff.id}", headers=auth_headers("owner@example.org"))
    assert resp.status_code == 204  # local removal still succeeds


def test_steward_cannot_manage_users(client, seeded):
    staff_id = seeded["users"]["staff"].id
    assert client.post("/users", json={"username": "x"}, headers=auth_headers("steward@example.org")).status_code == 403
    assert client.patch(f"/users/{staff_id}", json={"role": "owner"}, headers=auth_headers("steward@example.org")).status_code == 403
    assert client.delete(f"/users/{staff_id}", headers=auth_headers("steward@example.org")).status_code == 403


def test_create_user_provisions_password_account_by_default(client, seeded, monkeypatch):
    """Default mode: no outbound email. The Admin API creates the account
    under a synthetic identity (no real email needed), and the generated
    password comes back once in the response so the owner can hand it off."""
    dev_sign_in_supabase_accounts(monkeypatch, url="https://your-project-ref.supabase.co", service_key="service-role-key")

    fake_id = "auth-subject-123"
    with patch.object(httpx, "post", return_value=_fake_response(200, {"id": fake_id})) as mock_post:
        resp = client.post(
            "/users", json={"username": "new.hire", "role": "staff"},
            headers=auth_headers("owner@example.org"),
        )
    assert resp.status_code == 201
    body = resp.json()
    assert body["temporary_password"]
    assert body["setup_link"] is None
    assert len(body["temporary_password"]) == 12

    mock_post.assert_called_once()
    args, kwargs = mock_post.call_args
    assert args[0] == "https://your-project-ref.supabase.co/auth/v1/admin/users"
    assert kwargs["json"]["email"] == "new.hire@users.referralfinderx.internal"
    assert kwargs["json"]["password"] == body["temporary_password"]
    assert kwargs["json"]["email_confirm"] is True
    assert kwargs["json"]["user_metadata"] == {"must_change_password": True}
    assert kwargs["headers"]["apikey"] == "service-role-key"
    assert kwargs["headers"]["Authorization"] == "Bearer service-role-key"


def test_create_user_link_mode_generates_setup_link_not_password(client, seeded, monkeypatch):
    dev_sign_in_supabase_accounts(monkeypatch, url="https://your-project-ref.supabase.co", service_key="service-role-key")
    monkeypatch.setattr(users_module, "FRONTEND_URL", "https://app.example.org")

    created = _fake_response(200, {"id": "auth-subject-456"})
    # The setup link is our own URL carrying the one-time hashed token in the
    # fragment -- never Supabase's action_link, whose verify redirect returns
    # session tokens in the URL and is refused by the PKCE client.
    link_resp = _fake_response(200, {"action_link": "https://your-project-ref.supabase.co/verify?token=abc",
                                     "hashed_token": "pkce_hash_abc"})
    with patch.object(httpx, "post", side_effect=[created, link_resp]) as mock_post:
        resp = client.post(
            "/users", json={"username": "new.hire", "role": "staff", "provisioning": "link"},
            headers=auth_headers("owner@example.org"),
        )
    assert resp.status_code == 201
    body = resp.json()
    assert body["temporary_password"] is None
    assert body["setup_link"] == "https://app.example.org/#setup_token=pkce_hash_abc&type=recovery"

    assert mock_post.call_count == 2
    link_args, link_kwargs = mock_post.call_args_list[1]
    assert link_args[0] == "https://your-project-ref.supabase.co/auth/v1/admin/generate_link"
    assert link_kwargs["json"] == {
        "type": "recovery", "email": "new.hire@users.referralfinderx.internal", "redirect_to": "https://app.example.org",
    }


def test_create_user_link_mode_requires_frontend_url_configured(client, seeded, monkeypatch):
    dev_sign_in_supabase_accounts(monkeypatch, url="https://your-project-ref.supabase.co", service_key="service-role-key")
    monkeypatch.setattr(users_module, "FRONTEND_URL", "")

    with patch.object(httpx, "post", return_value=_fake_response(200, {"id": "auth-subject-456"})):
        resp = client.post(
            "/users", json={"username": "new.hire", "role": "staff", "provisioning": "link"},
            headers=auth_headers("owner@example.org"),
        )
    assert resp.status_code == 500


def test_create_user_uses_email_invite_when_flag_enabled(client, seeded, monkeypatch):
    """SUPABASE_EMAIL_PROVISIONING=1 restores the original invite-email flow --
    kept working side by side with the default for when the org's email
    deliverability is fixed. Requires a real email on the user being created."""
    dev_sign_in_supabase_accounts(monkeypatch, url="https://your-project-ref.supabase.co", service_key="service-role-key")
    monkeypatch.setattr(users_module, "SUPABASE_EMAIL_PROVISIONING", True)

    with patch.object(httpx, "post", return_value=_fake_response(200)) as mock_post:
        resp = client.post(
            "/users", json={"username": "new.hire", "email": "new.hire@example.org", "role": "staff"},
            headers=auth_headers("owner@example.org"),
        )
    assert resp.status_code == 201
    assert resp.json()["temporary_password"] is None

    mock_post.assert_called_once()
    args, kwargs = mock_post.call_args
    assert args[0] == "https://your-project-ref.supabase.co/auth/v1/invite"
    assert kwargs["json"] == {"email": "new.hire@example.org"}


def test_create_user_email_invite_requires_a_real_email(client, seeded, monkeypatch):
    monkeypatch.setattr(users_module, "SUPABASE_EMAIL_PROVISIONING", True)
    resp = client.post(
        "/users", json={"username": "new.hire", "role": "staff"},
        headers=auth_headers("owner@example.org"),
    )
    assert resp.status_code == 400


def test_create_user_fails_and_creates_no_local_row_if_provisioning_fails(client, seeded, monkeypatch):
    dev_sign_in_supabase_accounts(monkeypatch, url="https://your-project-ref.supabase.co", service_key="service-role-key")

    with patch.object(httpx, "post", return_value=_fake_response(500, text="boom")):
        resp = client.post(
            "/users", json={"username": "fails", "role": "staff"},
            headers=auth_headers("owner@example.org"),
        )
    assert resp.status_code == 502
    listed = client.get("/users", headers=auth_headers("owner@example.org")).json()
    assert "fails" not in [u["username"] for u in listed]


def test_create_user_refuses_if_supabase_account_already_exists_but_unresolvable(client, seeded, monkeypatch):
    """An identity that cannot be resolved is refused, and no row is written. A 201 with a row bound to no
    subject would let the sign-in fallback (the legacy email claim, `auth_subject IS NULL`) hand it to whoever
    held the existing identity."""
    dev_sign_in_supabase_accounts(monkeypatch, url="https://your-project-ref.supabase.co", service_key="service-role-key")

    # Every httpx.post call (including the generate_link lookup that follows
    # an "already exists" response) hits this same mock, so the lookup fails
    # too here -- covers the case where we truly can't resolve an id.
    already_registered = _fake_response(422, {"msg": "User already registered"})
    with patch.object(httpx, "post", return_value=already_registered), \
         patch.object(httpx, "delete") as mock_delete:
        resp = client.post(
            "/users", json={"username": "existing.auth", "role": "staff"},
            headers=auth_headers("owner@example.org"),
        )
    assert resp.status_code == 502
    mock_delete.assert_not_called()
    listed = client.get("/users", headers=auth_headers("owner@example.org")).json()
    assert "existing.auth" not in [u["username"] for u in listed]


def test_create_user_replaces_a_leftover_supabase_account(client, seeded, monkeypatch):
    """When the auth account already exists (e.g. a previous local removal that didn't reach Supabase) and no
    row claims it, it is deleted -- ending its sessions -- and a fresh account is created. Adopting it instead
    would keep any refresh token it still had working on the new account."""
    dev_sign_in_supabase_accounts(monkeypatch, url="https://your-project-ref.supabase.co", service_key="service-role-key")

    already_registered = _fake_response(422, {"msg": "User already registered"})
    found_user = _fake_response(200, {"id": "existing-id-456"})
    created = _fake_response(200, {"id": "fresh-id-789"})
    with patch.object(httpx, "post", side_effect=[already_registered, found_user, created]) as mock_post, \
         patch.object(httpx, "delete", return_value=_fake_response(200)) as mock_delete, \
         patch.object(httpx, "put") as mock_put:
        resp = client.post(
            "/users", json={"username": "existing.auth", "role": "staff"},
            headers=auth_headers("owner@example.org"),
        )
    assert resp.status_code == 201
    body = resp.json()
    assert body["temporary_password"]
    mock_put.assert_not_called()  # the leftover's password is never reset and reused

    assert mock_post.call_count == 3
    lookup_args, lookup_kwargs = mock_post.call_args_list[1]
    assert lookup_args[0] == "https://your-project-ref.supabase.co/auth/v1/admin/generate_link"
    assert lookup_kwargs["json"] == {"type": "recovery", "email": "existing.auth@users.referralfinderx.internal"}
    assert mock_delete.call_args[0][0] == "https://your-project-ref.supabase.co/auth/v1/admin/users/existing-id-456"


def test_create_user_fails_without_service_role_key_configured(client, seeded, monkeypatch):
    dev_sign_in_supabase_accounts(monkeypatch, url="https://your-project-ref.supabase.co", service_key=None)

    resp = client.post(
        "/users", json={"username": "nope", "role": "staff"},
        headers=auth_headers("owner@example.org"),
    )
    # A missing setting is "not available", never a server fault.
    assert resp.status_code == 503


def test_only_owner_can_reset_password(client, seeded):
    staff_id = seeded["users"]["staff"].id
    assert client.post(f"/users/{staff_id}/reset-password", headers=auth_headers("staff@example.org")).status_code == 403
    assert client.post(f"/users/{staff_id}/reset-password", headers=auth_headers("steward@example.org")).status_code == 403


def test_reset_password_not_found(client, seeded):
    resp = client.post("/users/does-not-exist/reset-password", headers=auth_headers("owner@example.org"))
    assert resp.status_code == 404


def test_reset_password_fails_without_linked_auth_account(client, seeded):
    """Seeded users have no auth_subject until they've either logged in once
    (old email-invite flow) or been created under a local provisioning mode."""
    staff_id = seeded["users"]["staff"].id
    resp = client.post(f"/users/{staff_id}/reset-password", headers=auth_headers("owner@example.org"))
    assert resp.status_code == 400


def test_reset_password_success(client, seeded, db_session, monkeypatch):
    staff = seeded["users"]["staff"]
    staff.auth_subject = "auth-subject-123"
    db_session.commit()

    dev_sign_in_supabase_accounts(monkeypatch, url="https://your-project-ref.supabase.co", service_key="service-role-key")

    with patch.object(httpx, "put", return_value=_fake_response(200)) as mock_put:
        resp = client.post(f"/users/{staff.id}/reset-password", headers=auth_headers("owner@example.org"))
    assert resp.status_code == 200
    body = resp.json()
    assert len(body["temporary_password"]) == 12
    assert body["setup_link"] is None

    mock_put.assert_called_once()
    args, kwargs = mock_put.call_args
    assert args[0] == "https://your-project-ref.supabase.co/auth/v1/admin/users/auth-subject-123"
    assert kwargs["json"] == {"password": body["temporary_password"], "user_metadata": {"must_change_password": True}}
    assert kwargs["headers"]["apikey"] == "service-role-key"


def test_reset_password_link_mode(client, seeded, db_session, monkeypatch):
    staff = seeded["users"]["staff"]
    staff.auth_subject = "auth-subject-123"
    staff.auth_email = "staff@example.org"
    db_session.commit()

    dev_sign_in_supabase_accounts(monkeypatch, url="https://your-project-ref.supabase.co", service_key="service-role-key")
    monkeypatch.setattr(users_module, "FRONTEND_URL", "https://app.example.org")

    link_resp = _fake_response(200, {"action_link": "https://your-project-ref.supabase.co/verify?token=xyz",
                                     "hashed_token": "pkce_hash_xyz"})
    with patch.object(httpx, "post", return_value=link_resp) as mock_post:
        resp = client.post(
            f"/users/{staff.id}/reset-password", json={"provisioning": "link"},
            headers=auth_headers("owner@example.org"),
        )
    assert resp.status_code == 200
    body = resp.json()
    assert body["temporary_password"] is None
    assert body["setup_link"] == "https://app.example.org/#setup_token=pkce_hash_xyz&type=recovery"
    mock_post.assert_called_once()
    args, kwargs = mock_post.call_args
    assert kwargs["json"] == {"type": "recovery", "email": "staff@example.org", "redirect_to": "https://app.example.org"}


def test_reset_password_fails_if_supabase_update_fails(client, seeded, db_session, monkeypatch):
    staff = seeded["users"]["staff"]
    staff.auth_subject = "auth-subject-123"
    db_session.commit()

    dev_sign_in_supabase_accounts(monkeypatch, url="https://your-project-ref.supabase.co", service_key="service-role-key")

    with patch.object(httpx, "put", return_value=_fake_response(500, text="boom")):
        resp = client.post(f"/users/{staff.id}/reset-password", headers=auth_headers("owner@example.org"))
    assert resp.status_code == 502


# --- suspension and session revocation ----------------------------------------
#
# Without these, an access token would stay valid for up to an hour after
# sign-out, and the only way to revoke an account would be to delete it -- so
# the safe operational action and the destructive one would be the same action.

OWNER = "owner@example.org"


def test_only_an_owner_can_disable_an_account(client, seeded):
    staff = seeded["users"]["staff"]
    for who in ("lite@example.org", "staff@example.org", "steward@example.org"):
        resp = client.patch(f"/users/{staff.id}", json={"disabled": True}, headers=auth_headers(who))
        assert resp.status_code == 403


def test_disabling_an_account_marks_it_and_revokes_its_sessions(client, seeded, db_session):
    staff = seeded["users"]["staff"]
    resp = client.patch(f"/users/{staff.id}", json={"disabled": True}, headers=auth_headers(OWNER))

    assert resp.status_code == 200
    assert resp.json()["disabled_at"] is not None
    db_session.expire_all()
    refreshed = db_session.get(type(staff), staff.id)
    assert refreshed.disabled_at is not None
    # Disabling revokes too, so re-enabling later is a clean start rather than
    # something that quietly resurrects whatever sessions were open.
    assert refreshed.sessions_valid_from is not None


def test_re_enabling_clears_the_disabled_mark(client, seeded, db_session):
    staff = seeded["users"]["staff"]
    client.patch(f"/users/{staff.id}", json={"disabled": True}, headers=auth_headers(OWNER))
    resp = client.patch(f"/users/{staff.id}", json={"disabled": False}, headers=auth_headers(OWNER))

    assert resp.status_code == 200
    assert resp.json()["disabled_at"] is None


def test_an_owner_cannot_disable_themselves(client, seeded):
    """Same anti-lockout rule as deleting and demoting: there may be no other
    owner to undo it."""
    owner = seeded["users"]["owner"]
    resp = client.patch(f"/users/{owner.id}", json={"disabled": True}, headers=auth_headers(OWNER))
    assert resp.status_code == 400


def test_sign_out_everywhere_is_owner_only(client, seeded):
    staff = seeded["users"]["staff"]
    for who in ("lite@example.org", "staff@example.org", "steward@example.org"):
        resp = client.post(f"/users/{staff.id}/sign-out-everywhere", headers=auth_headers(who))
        assert resp.status_code == 403


def test_sign_out_everywhere_marks_the_account(client, seeded, db_session):
    staff = seeded["users"]["staff"]
    resp = client.post(f"/users/{staff.id}/sign-out-everywhere", headers=auth_headers(OWNER))

    assert resp.status_code == 200
    db_session.expire_all()
    assert db_session.get(type(staff), staff.id).sessions_valid_from is not None


def test_an_owner_may_sign_themselves_out_everywhere(client, seeded):
    """Allowed on purpose -- "I left myself signed in on the front desk machine"
    is the most likely reason anyone reaches for this."""
    owner = seeded["users"]["owner"]
    resp = client.post(f"/users/{owner.id}/sign-out-everywhere", headers=auth_headers(OWNER))
    assert resp.status_code == 200


def test_sign_out_everywhere_is_tenant_scoped(client, seeded, db_session):
    from app.models import Organization, Role, User

    other_org = Organization(name="Other Org", slug="other-org-signout")
    db_session.add(other_org)
    db_session.flush()
    outsider = User(org_id=other_org.id, username="outsider", email="outsider@example.org",
                    auth_email="outsider@example.org", role=Role.staff)
    db_session.add(outsider)
    db_session.commit()

    resp = client.post(f"/users/{outsider.id}/sign-out-everywhere", headers=auth_headers(OWNER))
    assert resp.status_code == 404


# --- renaming an account ------------------------------------------------------
#
# Naming conventions are still being settled before access widens, so people ask
# for a different username by filing a ticket and a Master applies it here.
#
# The thing that makes this more than a column update: for a locally-provisioned
# account the username *is* the sign-in name -- Supabase holds
# {username}@users.referralfinderx.internal as its identity -- so the rename has
# to move that identity too, or it locks the person out of the account it was
# meant to help. Accounts still on the legacy email-invite flow sign in with a
# real address instead, and for them the username is only a label.

AUTH_DOMAIN = "users.referralfinderx.internal"


def _live_supabase(monkeypatch):
    dev_sign_in_supabase_accounts(monkeypatch, url="https://your-project-ref.supabase.co", service_key="service-role-key")


def _provisioned_locally(db_session, target, auth_subject="auth-subject-123"):
    """Make a seeded user look like one created through the default flow: signing
    in by username under the synthetic domain, with its Supabase id captured."""
    target.auth_email = f"{target.username}@{AUTH_DOMAIN}"
    target.auth_subject = auth_subject
    db_session.commit()


def test_renaming_a_username_account_moves_its_supabase_identity(client, seeded, db_session, monkeypatch):
    staff = seeded["users"]["staff"]
    _provisioned_locally(db_session, staff)
    _live_supabase(monkeypatch)

    with patch.object(httpx, "put", return_value=_fake_response(200)) as mock_put:
        resp = client.patch(f"/users/{staff.id}", json={"username": "j.smith"}, headers=auth_headers(OWNER))

    assert resp.status_code == 200
    assert resp.json()["username"] == "j.smith"
    assert resp.json()["sign_in_name_changed"] is True

    mock_put.assert_called_once()
    args, kwargs = mock_put.call_args
    assert args[0] == "https://your-project-ref.supabase.co/auth/v1/admin/users/auth-subject-123"
    # Confirmed on the spot, exactly as at creation: nothing can receive a
    # verification message at an address on a domain that delivers no mail.
    assert kwargs["json"] == {"email": f"j.smith@{AUTH_DOMAIN}", "email_confirm": True}
    assert kwargs["headers"]["apikey"] == "service-role-key"

    db_session.expire_all()
    refreshed = db_session.get(type(staff), staff.id)
    assert refreshed.username == "j.smith"
    assert refreshed.auth_email == f"j.smith@{AUTH_DOMAIN}"


def test_renaming_normalizes_the_new_username(client, seeded):
    staff = seeded["users"]["staff"]
    resp = client.patch(f"/users/{staff.id}", json={"username": "  J.Smith  "}, headers=auth_headers(OWNER))
    assert resp.status_code == 200
    assert resp.json()["username"] == "j.smith"


def test_renaming_a_real_mailbox_account_leaves_its_auth_identity_alone(client, seeded, db_session, monkeypatch):
    """These accounts sign in with an address, not a username -- the client only
    derives the synthetic address for an identifier with no "@" in it. So the
    username is a label for them, and renaming one must not touch Supabase."""
    staff = seeded["users"]["staff"]
    assert staff.auth_email == "staff@example.org"
    _live_supabase(monkeypatch)

    with patch.object(httpx, "put") as mock_put, \
         patch.object(httpx, "post") as mock_post:
        resp = client.patch(f"/users/{staff.id}", json={"username": "j.smith"}, headers=auth_headers(OWNER))

    assert resp.status_code == 200
    assert resp.json()["username"] == "j.smith"
    # Nothing about how they sign in moved, and the response says so.
    assert resp.json()["sign_in_name_changed"] is False
    mock_put.assert_not_called()
    mock_post.assert_not_called()

    db_session.expire_all()
    refreshed = db_session.get(type(staff), staff.id)
    assert refreshed.auth_email == "staff@example.org"


def test_renaming_can_resolve_a_missing_auth_subject(client, seeded, db_session, monkeypatch):
    """Accounts predating local provisioning have no auth_subject captured. Look
    the id up by the address they hold today rather than refusing outright."""
    staff = seeded["users"]["staff"]
    staff.auth_email = f"staff@{AUTH_DOMAIN}"
    db_session.commit()
    assert staff.auth_subject is None
    _live_supabase(monkeypatch)

    found = _fake_response(200, {"id": "resolved-id-321"})
    with patch.object(httpx, "post", return_value=found), \
         patch.object(httpx, "put", return_value=_fake_response(200)) as mock_put:
        resp = client.patch(f"/users/{staff.id}", json={"username": "j.smith"}, headers=auth_headers(OWNER))

    assert resp.status_code == 200
    assert mock_put.call_args[0][0] == "https://your-project-ref.supabase.co/auth/v1/admin/users/resolved-id-321"


def test_renaming_refuses_when_the_auth_account_cannot_be_found(client, seeded, db_session, monkeypatch):
    """Renaming without moving the identity would leave them unable to sign in
    under either name, so refuse rather than half-apply it."""
    staff = seeded["users"]["staff"]
    staff.auth_email = f"staff@{AUTH_DOMAIN}"
    db_session.commit()
    _live_supabase(monkeypatch)

    with patch.object(httpx, "post", return_value=_fake_response(500, text="nope")), \
         patch.object(httpx, "put") as mock_put:
        resp = client.patch(f"/users/{staff.id}", json={"username": "j.smith"}, headers=auth_headers(OWNER))

    assert resp.status_code == 502
    mock_put.assert_not_called()
    listed = client.get("/users", headers=auth_headers(OWNER)).json()
    assert "staff" in [u["username"] for u in listed]


def test_a_failed_rebind_changes_nothing_locally(client, seeded, db_session, monkeypatch):
    """The Supabase call is the only part of this route that can fail remotely,
    so it runs before any local assignment -- including the other fields in the
    same request, which must not land on their own."""
    staff = seeded["users"]["staff"]
    _provisioned_locally(db_session, staff)
    _live_supabase(monkeypatch)

    with patch.object(httpx, "put", return_value=_fake_response(500, text="boom")):
        resp = client.patch(f"/users/{staff.id}", json={"username": "j.smith", "role": "steward"},
                            headers=auth_headers(OWNER))

    assert resp.status_code == 502
    # Fixed words; the sign-in service's own text never reaches the caller.
    assert resp.json()["detail"] == users_module.SIGN_IN_SERVICE_FAILED
    assert "boom" not in resp.text
    listed = {u["username"]: u for u in client.get("/users", headers=auth_headers(OWNER)).json()}
    assert "j.smith" not in listed
    assert listed["staff"]["role"] == "staff"


def test_renaming_to_a_taken_username_conflicts(client, seeded):
    staff = seeded["users"]["staff"]
    resp = client.patch(f"/users/{staff.id}", json={"username": "steward"}, headers=auth_headers(OWNER))
    assert resp.status_code == 409
    assert "steward" in resp.json()["detail"]


def test_renaming_to_the_same_username_is_not_a_conflict(client, seeded):
    """The account already holds it -- refusing this would make a no-op look
    like a collision with itself."""
    staff = seeded["users"]["staff"]
    resp = client.patch(f"/users/{staff.id}", json={"username": "staff"}, headers=auth_headers(OWNER))
    assert resp.status_code == 200
    assert resp.json()["sign_in_name_changed"] is False


def test_renaming_refuses_a_username_that_normalizes_to_nothing(client, seeded):
    staff = seeded["users"]["staff"]
    for attempt in ("", "   "):
        resp = client.patch(f"/users/{staff.id}", json={"username": attempt}, headers=auth_headers(OWNER))
        assert resp.status_code == 422, attempt


def test_renaming_refuses_a_username_with_an_at_symbol(client, seeded):
    """Same rule as creation: a username that would be refused at creation must
    not become reachable through a rename."""
    staff = seeded["users"]["staff"]
    resp = client.patch(f"/users/{staff.id}", json={"username": "person@example.org"},
                        headers=auth_headers(OWNER))
    assert resp.status_code == 422


def test_only_an_owner_can_rename_an_account(client, seeded):
    staff = seeded["users"]["staff"]
    for who in ("lite@example.org", "staff@example.org", "steward@example.org"):
        resp = client.patch(f"/users/{staff.id}", json={"username": "j.smith"}, headers=auth_headers(who))
        assert resp.status_code == 403, who


def test_renaming_is_tenant_scoped(client, seeded, db_session):
    from app.models import Organization, Role, User

    other_org = Organization(name="Other Org", slug="other-org-rename")
    db_session.add(other_org)
    db_session.flush()
    outsider = User(org_id=other_org.id, username="outsider", email="outsider@example.org",
                    auth_email="outsider@example.org", role=Role.staff)
    db_session.add(outsider)
    db_session.commit()

    resp = client.patch(f"/users/{outsider.id}", json={"username": "renamed"}, headers=auth_headers(OWNER))
    assert resp.status_code == 404
    db_session.expire_all()
    assert db_session.get(User, outsider.id).username == "outsider"


def test_an_owner_can_rename_themselves(client, seeded, db_session, monkeypatch):
    """Allowed, unlike demoting or disabling yourself: a name is not access, so
    there is no lockout to protect against -- provided the identity moves with
    it, which is what the response confirms."""
    owner = seeded["users"]["owner"]
    _provisioned_locally(db_session, owner, auth_subject="owner-auth-subject")
    _live_supabase(monkeypatch)

    with patch.object(httpx, "put", return_value=_fake_response(200)):
        resp = client.patch(f"/users/{owner.id}", json={"username": "the.boss"}, headers=auth_headers(OWNER))

    assert resp.status_code == 200
    assert resp.json()["username"] == "the.boss"
    assert resp.json()["sign_in_name_changed"] is True


def test_a_disabled_account_can_still_be_renamed(client, seeded):
    """Same as every other field on this route: suspension hides an account, it
    does not freeze its record."""
    staff = seeded["users"]["staff"]
    client.patch(f"/users/{staff.id}", json={"disabled": True}, headers=auth_headers(OWNER))

    resp = client.patch(f"/users/{staff.id}", json={"username": "j.smith"}, headers=auth_headers(OWNER))
    assert resp.status_code == 200
    assert resp.json()["username"] == "j.smith"
    assert resp.json()["disabled_at"] is not None


def test_renaming_a_deleted_account_is_not_found(client, seeded):
    staff = seeded["users"]["staff"]
    client.delete(f"/users/{staff.id}", headers=auth_headers(OWNER))

    resp = client.patch(f"/users/{staff.id}", json={"username": "j.smith"}, headers=auth_headers(OWNER))
    assert resp.status_code == 404


def test_renaming_and_the_display_name_together_apply_both(client, seeded):
    staff = seeded["users"]["staff"]
    resp = client.patch(f"/users/{staff.id}", json={"username": "j.smith", "display_name": "Jane Smith"},
                        headers=auth_headers(OWNER))
    assert resp.status_code == 200
    assert resp.json()["username"] == "j.smith"
    assert resp.json()["display_name"] == "Jane Smith"


def test_updating_without_a_username_leaves_it_alone(client, seeded):
    """Omitted means "not being changed" -- a display-name save must not blank
    the account's username."""
    staff = seeded["users"]["staff"]
    resp = client.patch(f"/users/{staff.id}", json={"display_name": "Jane Smith"}, headers=auth_headers(OWNER))
    assert resp.status_code == 200
    assert resp.json()["username"] == "staff"
    assert resp.json()["sign_in_name_changed"] is False


# --- email-delivered invites (provisioning="email") -------------------------
#
# "email" is the link mode plus delivery: same synthetic identity, same
# one-time setup link, and then the application mails the link via Resend
# (app/emailer.py). The mail step runs after the commit and fails soft --
# email_sent=False with the link still in the response -- so a mail outage
# degrades to the copy/paste flow instead of unwinding the account.

def test_create_user_email_mode_requires_an_email(client, seeded):
    resp = client.post(
        "/users", json={"username": "mailed.hire", "role": "staff", "provisioning": "email"},
        headers=auth_headers("owner@example.org"),
    )
    assert resp.status_code == 400
    assert "email address is required" in resp.json()["detail"]


def test_create_user_email_mode_sends_the_setup_link(client, seeded, monkeypatch):
    from app import emailer as emailer_module

    sent = {}

    def fake_send(to_email, setup_link, kind="invite", **extra):
        sent.update(to=to_email, link=setup_link, kind=kind, **extra)
        return True

    monkeypatch.setattr(emailer_module, "send_setup_email", fake_send)
    # users.py imported the module, not the function, so the patch is seen.
    resp = client.post(
        "/users",
        json={"username": "mailed.hire", "email": "hire@example.org",
              "role": "staff", "provisioning": "email"},
        headers=auth_headers("owner@example.org"),
    )
    assert resp.status_code == 201
    body = resp.json()
    assert body["email_sent"] is True
    assert body["temporary_password"] is None
    assert body["setup_link"]  # still returned, in case Master wants it too
    assert sent["to"] == "hire@example.org"
    assert sent["kind"] == "invite"
    assert sent["link"] == body["setup_link"]
    # The mail says which username to sign in with and who sent it.
    assert sent["username"] == "mailed.hire"
    assert sent["invited_by"]
    assert sent["org_name"]


def test_create_user_email_mode_send_failure_degrades_to_the_link(client, seeded, monkeypatch):
    from app import emailer as emailer_module
    monkeypatch.setattr(emailer_module, "send_setup_email", lambda *a, **k: False)
    resp = client.post(
        "/users",
        json={"username": "mailed.hire2", "email": "hire2@example.org",
              "role": "staff", "provisioning": "email"},
        headers=auth_headers("owner@example.org"),
    )
    assert resp.status_code == 201
    body = resp.json()
    assert body["email_sent"] is False
    assert body["setup_link"]  # the copy/paste fallback


def test_create_user_password_mode_reports_no_email_state(client, seeded):
    resp = client.post(
        "/users", json={"username": "plain.hire", "role": "staff", "provisioning": "password"},
        headers=auth_headers("owner@example.org"),
    )
    assert resp.status_code == 201
    assert resp.json()["email_sent"] is None


def test_reset_password_email_mode_requires_an_email_on_record(client, seeded, db_session):
    staff = seeded["users"]["staff"]
    staff.auth_subject = "auth-subject-staff"
    staff.email = None
    db_session.commit()
    resp = client.post(
        f"/users/{staff.id}/reset-password", json={"provisioning": "email"},
        headers=auth_headers("owner@example.org"),
    )
    assert resp.status_code == 400
    assert "no email on record" in resp.json()["detail"]


def test_reset_password_email_mode_sends_a_recovery_link(client, seeded, db_session, monkeypatch):
    from app import emailer as emailer_module
    staff = seeded["users"]["staff"]
    staff.auth_subject = "auth-subject-staff"
    db_session.commit()

    sent = {}

    def fake_send(to_email, setup_link, kind="invite", **extra):
        sent.update(to=to_email, kind=kind, **extra)
        return True

    monkeypatch.setattr(emailer_module, "send_setup_email", fake_send)
    resp = client.post(
        f"/users/{staff.id}/reset-password", json={"provisioning": "email"},
        headers=auth_headers("owner@example.org"),
    )
    assert resp.status_code == 200
    body = resp.json()
    assert body["email_sent"] is True
    assert body["setup_link"]
    assert sent["to"] == "staff@example.org"
    assert sent["kind"] == "recovery"
    assert sent["username"] == staff.username
