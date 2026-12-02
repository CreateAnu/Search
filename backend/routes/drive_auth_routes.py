"""Multi-tenant Google Drive OAuth routes — /auth/google/*.

Thin per this codebase's routes/controllers split — the actual logic
lives in controllers/drive_auth_controller.py; these just wire HTTP in
and out.

As of V2_MULTI_TENANCY_PLAN.md Step 5, connecting Drive is something an
*already signed-in* tenant does — GET /login now requires the caller's
sign-in bearer token (see _require_signed_in_caller below) and every
other route here (/status, /picker-token, /disconnect) authenticates
the same way every other tenant-scoped route in this app does:
dependencies.get_tenant_context, built on the Step 3 sign-in session —
never a Drive-specific session type. There is no more separate "Drive
session token."

/login and /callback are still the two Google itself talks to (redirect
out, redirect back) — and GET /login specifically is a full-page
navigation the frontend opens in a popup (window.open, not fetch()),
which is why it can't just take an `Authorization` header like every
other route below. POST /login-ticket is the fix for that: a real
fetch() (Authorization header goes through fine there) that exchanges
the caller's ordinary sign-in session for a short-lived, single-purpose
ticket — see controllers/drive_auth_controller.mint_connect_ticket —
and GET /login takes *that* ticket as its query param instead of the
caller's real session token, which as of this handoff never appears in
a URL, a popup address bar, or a server access log at all.

/callback redirects to config.drive_frontend_callback_url (a page the
frontend serves — see frontend/drive-callback.html) the same fragment-
not-query-string way routes/signin_routes.py's callback does, and for
the same reason (server logs / Referer headers) — except there's no
session token to hand back here (the caller already had one before this
flow started): just `connected=true&email=...` or `error=...`.

drive_frontend_callback_url is optional, though — with it unset,
/callback falls back to returning the result as plain JSON, same as
before any frontend existed. That fallback is what makes this base
testable/curl-able in isolation without a frontend running at all.
"""
from __future__ import annotations

from typing import Optional
from urllib.parse import quote

from fastapi import APIRouter, Cookie, Depends, HTTPException, Query
from fastapi.concurrency import run_in_threadpool
from fastapi.responses import RedirectResponse

from config import Settings
from controllers import drive_auth_controller
from controllers.drive_auth_controller import OAuthCallbackError
from dependencies import get_config, get_tenancy_store, get_tenant_context, get_user_drive_storage
from services.drive_storage import DriveStorage
from services.tenancy.tenancy_service import TenantContext
from services.tenancy.tenancy_store import TenancyStore
from utils.admin_auth import InvalidTokenError

router = APIRouter(prefix="/auth/google", tags=["drive-auth"])

# Short-lived, holds only a random CSRF state value — never a
# credential — so it doesn't run into the cookie/CORS question the
# session token itself avoids entirely by being a bearer token instead
# (see dependencies.require_tenant_user's docstring). A second cookie,
# _CONNECT_COOKIE, rides alongside it — see login()/callback() below.
_STATE_COOKIE = "drive_oauth_state"
_CONNECT_COOKIE = "drive_connect_ticket"
_STATE_COOKIE_MAX_AGE_S = 600


def _require_multi_tenant_configured(config: Settings) -> None:
    if not config.multi_tenant_drive_configured:
        raise HTTPException(
            status_code=503,
            detail=(
                "Multi-tenant Drive isn't configured. Set GOOGLE_OAUTH_WEB_CLIENT_ID, "
                "GOOGLE_OAUTH_WEB_CLIENT_SECRET, GOOGLE_OAUTH_WEB_REDIRECT_URI, and "
                "DRIVE_SESSION_TOKEN_SECRET in .env — see V2_MULTI_TENANCY_PLAN.md Step 5. "
                "Also requires sign-in to be configured (see GET /auth/signin/login) — "
                "Drive is something a signed-in tenant connects, not a login of its own."
            ),
        )


@router.post("/login-ticket")
async def login_ticket(
    config: Settings = Depends(get_config),
    tenant_context: TenantContext = Depends(get_tenant_context),
):
    """Trades the caller's ordinary sign-in session (Authorization
    header, verified the normal way via get_tenant_context — same as
    every other tenant-scoped route in this app) for the same
    short-lived, single-purpose ticket GET /login below used to mint
    internally from a raw tenant_token. A real fetch(), so the header
    goes through fine — unlike GET /login itself, which is a full-page
    popup navigation and can't carry one. See
    controllers/drive_auth_controller.mint_connect_ticket for what this
    ticket actually is (10 minutes, single role, signed with
    config.drive_session_token_secret) and this module's docstring for
    why keeping the caller's *real* session token out of a URL entirely
    is worth this extra round trip.

    Also returns `email` — the address this same tenant already signed
    in with (see dependencies.get_tenant_context -> resolve_tenant_context
    -> the User row backing it). Not itself a credential, so unlike the
    ticket above, this is fine for the frontend to pass straight along
    as GET /login's `login_hint` query param: Google then already knows
    which account to use for the popup that opens next, instead of
    asking a signed-in tenant to pick or re-enter it as if this were
    the first time — see build_login_url's docstring for why that still
    doesn't skip the consent screen itself, only the redundant account
    step ahead of it."""
    _require_multi_tenant_configured(config)
    ticket = drive_auth_controller.mint_connect_ticket(config, tenant_context.tenant.id)
    return {"ticket": ticket, "email": tenant_context.user.email}


@router.get("/login")
async def login(
    ticket: str = Query(default="", description="a short-lived ticket from POST /login-ticket"),
    login_hint: str = Query(default="", description="the tenant's own email, from POST /login-ticket's response"),
    config: Settings = Depends(get_config),
    store: Optional[TenancyStore] = Depends(get_tenancy_store),
):
    """Redirects to Google's consent screen for the drive.file scope
    (see services/drive_storage.DRIVE_FILE_SCOPES) — but only for an
    already signed-in tenant. `ticket` comes from POST /login-ticket, a
    real fetch() call the frontend makes first with its ordinary session
    token in the Authorization header — never that raw token itself,
    which this route (a full-page navigation, opened via window.open,
    not fetch()) deliberately never sees. Sets two short-lived cookies:
    the usual CSRF state cookie, and this same ticket in _CONNECT_COOKIE
    for /callback below to re-verify — the ticket is single-purpose and
    10 minutes regardless, so reusing it here rather than minting a
    second one costs nothing extra.

    `login_hint` — passed straight through to
    drive_auth_controller.build_login_url; see that function's docstring
    and login_ticket's above for why this is safe to carry in a URL/
    popup address bar/server log the way the ticket itself deliberately
    isn't."""
    _require_multi_tenant_configured(config)
    if store is None:
        raise HTTPException(status_code=503, detail="sign-in isn't configured on this server")
    if not ticket:
        raise HTTPException(status_code=401, detail="missing ticket — call POST /auth/google/login-ticket first")
    try:
        drive_auth_controller.verify_connect_ticket(ticket, config)
    except InvalidTokenError as exc:
        raise HTTPException(status_code=401, detail=str(exc))

    state = drive_auth_controller.new_state_token()
    url = drive_auth_controller.build_login_url(config, state=state, login_hint=login_hint)
    redirect = RedirectResponse(url=url, status_code=307)
    cookie_secure = config.google_oauth_web_redirect_uri.startswith("https://")
    redirect.set_cookie(
        _STATE_COOKIE, state, max_age=_STATE_COOKIE_MAX_AGE_S, httponly=True, samesite="lax",
        # Tied to the configured redirect URI's own scheme (not hardcoded
        # True) so this stays a plain http:// cookie during local dev —
        # config.py's validator already requires that URI to start with
        # http:// or https://, so this is a real signal, not a guess.
        secure=cookie_secure,
    )
    redirect.set_cookie(
        _CONNECT_COOKIE, ticket, max_age=_STATE_COOKIE_MAX_AGE_S, httponly=True, samesite="lax",
        secure=cookie_secure,
    )
    return redirect


def _frontend_redirect(config: Settings, *, connected: bool = False, email: str = "", error: str = "") -> Optional[RedirectResponse]:
    """The popup-closing handoff to the frontend's own callback page — see
    this module's docstring. Returns None when drive_frontend_callback_url
    isn't set, so every call site below falls back to raising/returning
    JSON exactly as before a frontend existed."""
    if not config.drive_frontend_callback_url:
        return None
    fragment = f"connected=true&email={quote(email)}" if connected else f"error={quote(error)}"
    return RedirectResponse(url=f"{config.drive_frontend_callback_url}#{fragment}", status_code=307)


@router.get("/callback")
async def callback(
    code: str = "",
    state: str = "",
    drive_oauth_state: str = Cookie(default=""),
    drive_connect_ticket: str = Cookie(default=""),
    config: Settings = Depends(get_config),
    store: Optional[TenancyStore] = Depends(get_tenancy_store),
):
    _require_multi_tenant_configured(config)
    if store is None:
        raise HTTPException(status_code=503, detail="multi-tenant Drive isn't configured on this server")

    if not code:
        error = "missing 'code' from Google"
        redirect = _frontend_redirect(config, error=error)
        if redirect is not None:
            return redirect
        raise HTTPException(status_code=400, detail=error)

    if not state or not drive_oauth_state or state != drive_oauth_state:
        error = "invalid or expired OAuth state — start again at GET /auth/google/login"
        redirect = _frontend_redirect(config, error=error)
        if redirect is not None:
            return redirect
        raise HTTPException(status_code=400, detail=error)

    if not drive_connect_ticket:
        error = "missing connect ticket — start again at GET /auth/google/login"
        redirect = _frontend_redirect(config, error=error)
        if redirect is not None:
            return redirect
        raise HTTPException(status_code=400, detail=error)
    try:
        tenant_id = drive_auth_controller.verify_connect_ticket(drive_connect_ticket, config)
    except InvalidTokenError as exc:
        redirect = _frontend_redirect(config, error=str(exc))
        if redirect is not None:
            return redirect
        raise HTTPException(status_code=401, detail=str(exc))

    try:
        connection = await drive_auth_controller.handle_callback(config, store, tenant_id=tenant_id, code=code)
    except OAuthCallbackError as exc:
        redirect = _frontend_redirect(config, error=str(exc))
        if redirect is not None:
            return redirect
        raise HTTPException(status_code=502, detail=str(exc))

    redirect = _frontend_redirect(config, connected=True, email=connection.google_email)
    if redirect is not None:
        return redirect
    return {"connected": True, "email": connection.google_email}


@router.get("/status")
async def status(
    tenant_context: TenantContext = Depends(get_tenant_context),
    store: Optional[TenancyStore] = Depends(get_tenancy_store),
):
    """Proves the session -> credentials chain works end to end without
    touching real Drive storage — useful for testing this base in
    isolation. Not a substitute for exercising
    dependencies.get_user_drive_storage itself once something actually
    calls it (POST /drive/import does)."""
    if store is None:
        raise HTTPException(status_code=503, detail="multi-tenant Drive isn't configured on this server")
    connection = await store.get_drive_connection(tenant_context.tenant.id)
    if connection is None:
        raise HTTPException(status_code=404, detail="no Drive connection found for this tenant")
    return {
        "connected": True, "email": connection.google_email, "root_folder_id": connection.root_folder_id,
    }


@router.get("/picker-token")
async def picker_token(
    config: Settings = Depends(get_config),
    drive: DriveStorage = Depends(get_user_drive_storage),
):
    """A short-lived Google access token + Picker's developer_key, for
    the frontend to hand to Google's Picker widget (see
    frontend/features/drive-import/drive-import.js). Distinct from this
    route's own auth: `get_user_drive_storage` already requires a valid
    tenant sign-in session (see dependencies.get_tenant_context) to
    reach this at all — what it returns here is a *different*,
    Google-issued token scoped to drive.file, since that's what Picker
    itself needs to talk to Google directly from the browser. Google,
    not this server, is what actually enforces what that token can
    touch.

    404s via get_user_drive_storage if this tenant hasn't connected
    Drive yet (no row in drive_connections) — same as every other route
    built on that dependency.

    app_id is required alongside access_token/developer_key — see
    config.py's google_picker_app_id comment for exactly why: without
    it, PickerBuilder.setAppId() on the frontend never gets called, and
    drive.file's per-file access grant silently never registers even
    though Picker's UI looks and behaves completely normally. Failing
    closed here (503, not "just omit app_id and hope") means that gets
    caught at picker-open time with a clear cause, instead of showing up
    later as an inexplicable Drive API 404 on every single import."""
    if not config.google_picker_api_key:
        raise HTTPException(status_code=503, detail="GOOGLE_PICKER_API_KEY isn't configured on this server")
    app_id = config.google_picker_app_id_resolved
    if not app_id:
        raise HTTPException(
            status_code=503,
            detail=(
                "GOOGLE_PICKER_APP_ID isn't configured and couldn't be derived from "
                "GOOGLE_OAUTH_WEB_CLIENT_ID — set GOOGLE_PICKER_APP_ID explicitly "
                "(see config.py's comment on it)"
            ),
        )
    access_token = await run_in_threadpool(drive.get_access_token)
    return {"access_token": access_token, "developer_key": config.google_picker_api_key, "app_id": app_id}


@router.delete("/disconnect")
async def disconnect(
    tenant_context: TenantContext = Depends(get_tenant_context),
    store: Optional[TenancyStore] = Depends(get_tenancy_store),
):
    """Removes our copy of the credential — doesn't revoke it at
    Google's end (the tenant can also do that themselves from
    myaccount.google.com/permissions)."""
    if store is None:
        raise HTTPException(status_code=503, detail="multi-tenant Drive isn't configured on this server")
    await store.delete_drive_connection(tenant_context.tenant.id)
    return {"disconnected": True}
