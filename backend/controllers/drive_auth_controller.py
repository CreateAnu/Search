"""Multi-tenant Google Drive OAuth — the self-serve counterpart to
scripts/drive_auth_setup.py's one-time, single-operator flow.

See V2_MULTI_TENANCY_PLAN.md Step 5. As of Step 5, this is keyed by
tenant_id, not a bare Google identity — connecting Drive is something an
*already signed-in* tenant does (Step 3's sign-in flow), never how an
account gets created in the first place. See "Why this shape" in the
plan doc for why identity (Step 3) and Drive permission (this file) are
deliberately two separate OAuth flows sharing one GCP client.

Talks to Google's token and userinfo endpoints over plain `requests` —
same house style as services/drive_storage.py (see that module's
docstring for why: a handful of REST calls doesn't need a generated
client wrapper) — rather than google_auth_oauthlib.flow.Flow. The one
place this deliberately keeps using a maintained library instead of
hand-rolled HTTP is the credential *object* itself
(google.oauth2.credentials.Credentials) once tokens are in hand — that
class's refresh/expiry handling is exactly the kind of security-
sensitive logic worth not reimplementing, same reasoning
services/drive_storage.py already applies to google-auth.

Deliberately does NOT touch controllers/admin_controller.py's existing
single-tenant upload path — that keeps reading the module-level
app.state.drive_storage (built from GOOGLE_OAUTH_TOKEN_FILE) exactly as
before. This is a separate, tenant-scoped path.
"""
from __future__ import annotations

import secrets
from datetime import datetime, timedelta, timezone
from urllib.parse import urlencode

import requests
from google.oauth2.credentials import Credentials

from config import Settings
from services.drive_storage import DRIVE_FILE_SCOPES, DriveStorage, DriveStorageError
from services.tenancy.models import DriveConnection
from services.tenancy.tenancy_store import TenancyStore
from utils.admin_auth import InvalidTokenError, issue_token, verify_token

_AUTHORIZE_URL = "https://accounts.google.com/o/oauth2/v2/auth"
_TOKEN_URL = "https://oauth2.googleapis.com/token"
_USERINFO_URL = "https://www.googleapis.com/oauth2/v3/userinfo"

# The "drive_connect" ticket — see build_login_url/mint_connect_ticket
# below. Distinct role from every other token this app issues (admin,
# "drive_user" — now retired, see verify_connect_ticket's docstring —
# and "tenant_user"), so this narrow, single-purpose ticket is never
# mistakable for (or usable as) an actual session.
_CONNECT_TICKET_ROLE = "drive_connect"
_CONNECT_TICKET_TTL_MINUTES = 10.0  # short — same ballpark as the CSRF
                                     # state cookie's 600s window this
                                     # rides alongside, see
                                     # routes/drive_auth_routes.py


class OAuthCallbackError(Exception):
    """Raised for any failure exchanging the code / fetching identity /
    creating the root folder — routes/drive_auth_routes.py turns this
    into a user-facing redirect with an error, not a raw 500."""


def build_login_url(config: Settings, *, state: str, login_hint: str = "") -> str:
    params = {
        "client_id": config.google_oauth_web_client_id,
        "redirect_uri": config.google_oauth_web_redirect_uri,
        "response_type": "code",
        "scope": "openid email " + " ".join(DRIVE_FILE_SCOPES),
        "access_type": "offline",   # required to get a refresh_token back at all
        "prompt": "consent",        # forces a refresh_token on every consent, not just the first
        "state": state,
        "include_granted_scopes": "true",
    }
    # login_hint — the email controllers/signin_controller.py's flow
    # already established for this same tenant a moment ago (see
    # routes/drive_auth_routes.py's login_ticket, the only caller: it
    # already has tenant_context.user.email right there). Doesn't skip
    # Google's consent screen itself — `prompt=consent` above still forces
    # that, and rightly so, this is a *permission* grant, not just an
    # identity check — but it does let Google skip the account-chooser/
    # re-login step for an account already signed into this browser,
    # instead of asking "which Google account?" again for someone who,
    # from the app's perspective, already answered that question at
    # sign-in. Omitted entirely (not sent as an empty param) when the
    # caller has no email on file, rather than passing an empty string
    # Google would just ignore anyway.
    if login_hint:
        params["login_hint"] = login_hint
    return f"{_AUTHORIZE_URL}?{urlencode(params)}"


def new_state_token() -> str:
    """CSRF `state` param — routes/drive_auth_routes.py (and, imported
    from here, routes/signin_routes.py) round-trips this through a
    short-lived cookie set at /login and compared at /callback. Standard
    OAuth state pattern; not itself a credential, just proof the
    callback belongs to a login this server initiated."""
    return secrets.token_urlsafe(24)


def mint_connect_ticket(config: Settings, tenant_id: str) -> str:
    """Step 5's answer to a real constraint: GET /auth/google/login is a
    full-page browser navigation (opened via window.open, not fetch()),
    so — unlike every other tenant-scoped route in this app — it can't
    carry an `Authorization` header. The frontend instead passes the
    caller's actual sign-in bearer token once, as a query param, to this
    endpoint only (see routes/drive_auth_routes.py's login handler);
    that's immediately exchanged here for this short-lived, narrowly-
    scoped ticket, which is what actually survives the round trip
    through Google's consent screen — via a cookie, not the URL, and
    good for 10 minutes, not the sign-in session's full ~7-day life. The
    original long-lived token is never itself carried through the
    redirect chain or written to a cookie.

    Reuses config.drive_session_token_secret as the signing key — that
    field predates Step 5 (it used to sign a long-lived Drive session
    token; see verify_connect_ticket's docstring for why that concept
    is retired) and is repurposed here rather than adding a fourth
    secret to .env for what's now a much narrower job."""
    return issue_token(
        username=tenant_id, secret=config.drive_session_token_secret,
        ttl_minutes=_CONNECT_TICKET_TTL_MINUTES, role=_CONNECT_TICKET_ROLE,
    )


def verify_connect_ticket(ticket: str, config: Settings) -> str:
    """Returns the tenant_id a mint_connect_ticket ticket was issued
    for, or raises InvalidTokenError.

    There is no more standalone "Drive session" concept as of Step 5 —
    every /auth/google/* route the frontend calls directly (status,
    picker-token, disconnect) now authenticates with the caller's
    ordinary tenant sign-in session (dependencies.get_tenant_context),
    same as /tenancy/*. This ticket exists purely to carry a tenant_id
    through the one leg of this flow that can't use that — the redirect
    through Google itself."""
    tenant_id, role = verify_token(ticket, config.drive_session_token_secret)
    if role != _CONNECT_TICKET_ROLE:
        raise InvalidTokenError(f"wrong token role for a Drive-connect ticket: {role!r}")
    return tenant_id


def _exchange_code(config: Settings, code: str) -> dict:
    response = requests.post(
        _TOKEN_URL,
        data={
            "code": code,
            "client_id": config.google_oauth_web_client_id,
            "client_secret": config.google_oauth_web_client_secret,
            "redirect_uri": config.google_oauth_web_redirect_uri,
            "grant_type": "authorization_code",
        },
        timeout=30,
    )
    if not response.ok:
        raise OAuthCallbackError(
            f"Google token exchange failed: {response.status_code} {response.text[:300]}"
        )
    return response.json()


def _fetch_userinfo(access_token: str) -> dict:
    response = requests.get(
        _USERINFO_URL, headers={"Authorization": f"Bearer {access_token}"}, timeout=30,
    )
    if not response.ok:
        raise OAuthCallbackError(
            f"could not fetch Google account info: {response.status_code} {response.text[:300]}"
        )
    return response.json()


async def handle_callback(
    config: Settings, store: TenancyStore, *, tenant_id: str, code: str,
) -> DriveConnection:
    """Exchanges `code`, upserts the drive_connections row for
    `tenant_id` (resolved by routes/drive_auth_routes.py from the
    connect ticket, never from anything in this request itself — see
    verify_connect_ticket), and creates the tenant's Drive root folder
    on first connect. Returns the resulting DriveConnection —
    routes/drive_auth_routes.py reports its email/status back to the
    frontend; unlike Step 3's sign-in callback, there's no new session
    token to hand back here, since the caller was already signed in
    before this flow even started.
    """
    token_response = _exchange_code(config, code)
    access_token = token_response.get("access_token", "")
    refresh_token = token_response.get("refresh_token", "")
    expires_in = token_response.get("expires_in")
    expiry = (
        datetime.now(timezone.utc) + timedelta(seconds=int(expires_in))
        if expires_in is not None else None
    )
    if not access_token:
        raise OAuthCallbackError("Google did not return an access_token")

    userinfo = _fetch_userinfo(access_token)
    google_account_id = userinfo.get("sub", "")
    email = userinfo.get("email", "")
    if not google_account_id or not email:
        raise OAuthCallbackError("Google account info was missing sub/email")

    connection = await store.upsert_drive_connection(
        tenant_id=tenant_id, google_account_id=google_account_id, google_email=email,
        access_token=access_token, refresh_token=refresh_token, expiry=expiry,
    )

    if not connection.root_folder_id:
        # First connect only (or a reconnect that somehow never got one)
        # — a returning tenant already has one, and create_root_folder is
        # idempotent-by-name anyway (_get_or_create_folder) if this ever
        # ran twice.
        credentials = Credentials(
            token=connection.access_token, refresh_token=connection.refresh_token,
            token_uri=_TOKEN_URL, client_id=config.google_oauth_web_client_id,
            client_secret=config.google_oauth_web_client_secret, scopes=DRIVE_FILE_SCOPES,
        )
        # root_folder_id="" here is a placeholder — this instance is only
        # ever used for the one create_root_folder call below, never for
        # upload/download, so it doesn't need a real one yet.
        drive = DriveStorage.from_credentials(credentials, root_folder_id="")
        try:
            root_folder_id = drive.create_root_folder(f"{email} archive")
        except DriveStorageError as exc:
            raise OAuthCallbackError(f"connected, but couldn't create a Drive folder: {exc}") from exc
        await store.set_drive_root_folder(connection.id, root_folder_id)
        connection = DriveConnection(
            id=connection.id, tenant_id=connection.tenant_id, provider=connection.provider,
            google_account_id=connection.google_account_id, google_email=connection.google_email,
            access_token=connection.access_token, refresh_token=connection.refresh_token,
            expiry=connection.expiry, root_folder_id=root_folder_id, status=connection.status,
        )

    return connection
