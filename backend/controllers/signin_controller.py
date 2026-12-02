"""Sign-in — narrow-scope ("openid email" only) Google OAuth used to
create/authenticate an account, deliberately separate from
controllers/drive_auth_controller.py's drive.file flow. See
V2_MULTI_TENANCY_PLAN.md Step 3 for the reasoning (identity vs.
permission) and the exact sequence handle_signin_callback needs to
perform.

Same house style as controllers/drive_auth_controller.py: plain
`requests` calls to Google's token/userinfo endpoints (no
google_auth_oauthlib.flow.Flow — a sign-in session never needs to call
Google again later, so there isn't even a Credentials object to keep
alive here), same utils/admin_auth HMAC session-token scheme, just a
third distinct role/secret (see _SESSION_ROLE / config.py's
tenant_session_token_secret).
"""
from __future__ import annotations

import secrets
from urllib.parse import urlencode

import requests

from config import Settings
from services.dataset_registry import DatasetRegistry
from services.tenancy.tenancy_service import ensure_default_tenant_and_dataset
from services.tenancy.tenancy_store import TenancyStore
from utils.admin_auth import InvalidTokenError, issue_token, verify_token

_AUTHORIZE_URL = "https://accounts.google.com/o/oauth2/v2/auth"
_TOKEN_URL = "https://oauth2.googleapis.com/token"
_USERINFO_URL = "https://www.googleapis.com/oauth2/v3/userinfo"

_SESSION_ROLE = "tenant_user"


class SignInCallbackError(Exception):
    """Raised for any failure exchanging the code / fetching identity —
    routes/signin_routes.py should turn this into a user-facing error,
    not a raw 500. Mirrors
    controllers/drive_auth_controller.OAuthCallbackError."""


def new_state_token() -> str:
    """A plain, random CSRF-nonce for the OAuth `state` param — no
    payload, nothing to verify beyond "does it match the cookie I set."
    Used to be imported from controllers/drive_auth_controller.py (which
    used the identical one-liner for the same purpose), but that
    function's job changed — Drive-connect's `state` now has to survive
    a top-level browser redirect and prove *which tenant* started the
    flow (see that module's docstring), so it carries a signed payload
    now, not just a nonce. This flow has no equivalent need — a signed-in
    tenant isn't part of the picture yet at /auth/signin/login, sign-in
    IS how one gets established — so it keeps the plain version,
    defined locally instead of sharing a same-named function that no
    longer means the same thing in both places."""
    return secrets.token_urlsafe(24)


def build_signin_url(config: Settings, *, state: str) -> str:
    """Step 3. Same authorize-URL construction as
    controllers/drive_auth_controller.build_login_url, but scope =
    "openid email" only — no drive.file, so Google's consent screen
    never asks for file access here. Reuses
    config.google_oauth_web_client_id/secret (the same GCP client the
    Drive-connect flow uses — see the plan doc's "Why this shape" for
    why no third OAuth client is needed) with a *different*
    redirect_uri: config.google_oauth_signin_redirect_uri."""
    params = {
        "client_id": config.google_oauth_web_client_id,
        "redirect_uri": config.google_oauth_signin_redirect_uri,
        "response_type": "code",
        "scope": "openid email",
        # No access_type=offline/prompt=consent here (unlike
        # drive_auth_controller.build_login_url) — this flow never
        # refreshes a token or calls Google again after the callback, so
        # there's no refresh_token to force-reissue on every consent.
        "state": state,
        "include_granted_scopes": "true",
    }
    return f"{_AUTHORIZE_URL}?{urlencode(params)}"


def _exchange_code(config: Settings, code: str) -> dict:
    response = requests.post(
        _TOKEN_URL,
        data={
            "code": code,
            "client_id": config.google_oauth_web_client_id,
            "client_secret": config.google_oauth_web_client_secret,
            "redirect_uri": config.google_oauth_signin_redirect_uri,
            "grant_type": "authorization_code",
        },
        timeout=30,
    )
    if not response.ok:
        raise SignInCallbackError(
            f"Google token exchange failed: {response.status_code} {response.text[:300]}"
        )
    return response.json()


def _fetch_userinfo(access_token: str) -> dict:
    response = requests.get(
        _USERINFO_URL, headers={"Authorization": f"Bearer {access_token}"}, timeout=30,
    )
    if not response.ok:
        raise SignInCallbackError(
            f"could not fetch Google account info: {response.status_code} {response.text[:300]}"
        )
    return response.json()


async def handle_signin_callback(
    config: Settings, tenancy_store: TenancyStore, registry: DatasetRegistry, *, code: str,
) -> str:
    """Step 3. Exchanges `code` (openid email scope), resolves/creates
    the user + their default tenant + dataset, and returns a signed
    session token for routes/signin_routes.py to hand back to the
    caller."""
    token_response = _exchange_code(config, code)
    access_token = token_response.get("access_token", "")
    if not access_token:
        raise SignInCallbackError("Google did not return an access_token")

    userinfo = _fetch_userinfo(access_token)
    email = userinfo.get("email", "")
    if not email:
        raise SignInCallbackError("Google account info was missing an email")

    user = await tenancy_store.get_or_create_user(email)
    await ensure_default_tenant_and_dataset(tenancy_store, user, registry)

    return issue_token(
        username=user.id, secret=config.tenant_session_token_secret,
        ttl_minutes=config.tenant_session_token_ttl_minutes, role=_SESSION_ROLE,
    )


def verify_signin_session(token: str, config: Settings) -> str:
    """Step 3/4. Returns the user_id a sign-in session token was issued
    for. Mirrors controllers/drive_auth_controller.verify_session
    exactly, just against tenant_session_token_secret/_SESSION_ROLE
    instead of drive_session_token_secret/"drive_user" — a sign-in
    session and a Drive session (and an admin token) should never be
    interchangeable."""
    user_id, role = verify_token(token, config.tenant_session_token_secret)
    if role != _SESSION_ROLE:
        raise InvalidTokenError(f"wrong token role for a sign-in session: {role!r}")
    return user_id
