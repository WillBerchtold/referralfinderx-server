"""`POST /auth/oidc/link`: redeem a setup link (app/sign_in_links.py).

The caller has just signed in at the clinic's own identity system and holds
an access token for this API, but no account here is linked to that identity
yet, so the ordinary signed-in dependency (which looks the account up) cannot
guard this route. `require_provider_identity` checks the token in full
instead (signature, issuer, audience, client, scope, tenant, times and the
second step) and hands over the identity; the link then decides which
account, if any, it may be linked to.

Only with `AUTH_PROVIDER=oidc`; with any other provider the route answers 404.
"""
from __future__ import annotations

from fastapi import Depends, Header, HTTPException, Request
from pydantic import BaseModel, Field
from sqlalchemy.orm import Session

from .. import auth_provider, sign_in_links
from ..db import get_db

ROUTE = "/auth/oidc/link"


class SignInLinkIn(BaseModel):
    code: str = Field(min_length=1, max_length=256)


class SignInLinkOut(BaseModel):
    username: str


def require_provider_identity(request: Request, authorization: str = Header(default=None)):
    """The verified identity of the caller's access token (no account lookup).
    401 for no or a bad token, 403 for a token without the second step."""
    provider = auth_provider.current()
    if not getattr(provider, "uses_setup_links", False):
        raise HTTPException(404, "Not Found")
    value = authorization if isinstance(authorization, str) and authorization else None
    return provider.authenticate(request, authorization=value)


def link(body: SignInLinkIn, db: Session = Depends(get_db),
         identity=Depends(require_provider_identity)) -> SignInLinkOut:
    account = sign_in_links.redeem(db, body.code, identity)
    return SignInLinkOut(username=account.username)
