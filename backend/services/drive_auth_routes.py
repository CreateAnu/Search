"""Multi-tenant Google Drive OAuth routes — /auth/google/*.

Thin per this codebase's routes/controllers split — the actual logic
lives in controllers/drive_auth_controller.py; these just wire HTTP in
and out. GET /login and GET /callback are the two Google itself talks
to (redirect out, redirect back); /status, /picker-token, and
/disconnect are for the frontend, authenticated the same
`Authorization: Bearer` way as /admin/* — see
dependencies.require_drive_user, which mirrors routes/admin_routes.py's
require_admin.

/callback redirects to config.drive_frontend_callback_url (a page the
frontend serves — see frontend/drive-callback.html) with the session
token in the URL *fragment*, never the query string, since that ends
up in server logs and Referer headers. That page's only job is to read
the fragment and hand the token off to wherever the frontend keeps it
(same place the admin-login token goes today — see
frontend/providers/drive-provider.js), via postMessage back to the
window.opener that started the flow (frontend/providers/drive-provider.js's
connect() opens /login in a popup, not a top-level navigation, so the
main app's in-memory state survives the round trip through Google).

drive_frontend_callback_url is optional, though — with it unset,
/callback falls back to returning the session token (or an error) as
plain JSON, same as before any frontend existed. That fallback is what
makes this base testable/curl-able in isolation without a frontend
running at all.
"""
from __future__ import annotations

from typing import Optional
from urllib.parse import quote

from fastapi import APIRouter, Cookie, Depends, HTTPException
from fastapi.concurrency import run_in_threadpool
from fastapi.responses import RedirectResponse

from config import Settings
from controllers import drive_auth_controller
from controllers.drive_auth_controller import OAuthCallbackError
from dependencies import get_config, get_drive_credentials_store, get_user_drive_storage, require_drive_user
from services.drive_credentials_store import DriveCredentialsStore
from services.drive_storage import DriveStorage

router = APIRouter(prefix="/auth/google", tags=["drive-auth"])

# Short-lived, holds only a random CSRF state value — never a
# credential — so it doesn't run into the cookie/CORS question the
# session token itself avoids entirely by being a bearer token instead
# (see dependencies.require_drive_user's docstring).
_STATE_COOKIE = "drive_oauth_state"
_STATE_COOKIE_MAX_AGE_S = 600


def _require_multi_tenant_configured(config: Settings) -> None:
    if not config.multi_tenant_drive_configured:
        raise HTTPException(
            status_code=503,
            detail=(
                "Multi-tenant Drive isn't configured. Set GOOGLE_OAUTH_WEB_CLIENT_ID, "
                "GOOGLE_OAUTH_WEB_CLIENT_SECRET, GOOGLE_OAUTH_WEB_REDIRECT_URI, "
                "DRIVE_SESSION_TOKEN_SECRET, and DRIVE_CREDENTIALS_ENCRYPTION_KEY in .env "
                "— see V1_SCOPE_DECISIONS.md \u00a72."
            ),
        )


@router.get("/login")
def login(config: Settings = Depends(get_config)):
    """Redirects to Google's consent screen for the drive.file scope
    (see services/drive_storage.DRIVE_FILE_SCOPES). Sets a short-lived
    state cookie, compared against the `state` Google echoes back to
    /callback — standard CSRF protection for an OAuth redirect."""
    _require_multi_tenant_configured(config)
    state = drive_auth_controller.new_state_token()
    url = drive_auth_controller.build_login_url(config, state=state)
    redirect = RedirectResponse(url=url, status_code=307)
    redirect.set_cookie(
        _STATE_COOKIE, state, max_age=_STATE_COOKIE_MAX_AGE_S, httponly=True, samesite="lax",
    )
    return redirect


def _frontend_redirect(config: Settings, *, token: str = "", error: str = "") -> Optional[RedirectResponse]:
    """The popup-closing handoff to the frontend's own callback page — see
    this module's docstring. Returns None when drive_frontend_callback_url
    isn't set, so every call site below falls back to raising/returning
    JSON exactly as before a frontend existed."""
    if not config.drive_frontend_callback_url:
        return None
    fragment = f"session_token={quote(token)}&token_type=Bearer" if token else f"error={quote(error)}"
    return RedirectResponse(url=f"{config.drive_frontend_callback_url}#{fragment}", status_code=307)


@router.get("/callback")
async def callback(
    code: str = "",
    state: str = "",
    drive_oauth_state: str = Cookie(default=""),
    config: Settings = Depends(get_config),
    store: Optional[DriveCredentialsStore] = Depends(get_drive_credentials_store),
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

    try:
        session_token = await drive_auth_controller.handle_callback(config, store, code=code)
    except OAuthCallbackError as exc:
        redirect = _frontend_redirect(config, error=str(exc))
        if redirect is not None:
            return redirect
        raise HTTPException(status_code=502, detail=str(exc))

    redirect = _frontend_redirect(config, token=session_token)
    if redirect is not None:
        return redirect
    return {"session_token": session_token, "token_type": "Bearer"}


@router.get("/status")
async def status(
    google_user_id: str = Depends(require_drive_user),
    store: Optional[DriveCredentialsStore] = Depends(get_drive_credentials_store),
):
    """Proves the session-token -> credentials chain works end to end
    without touching real Drive storage — useful for testing this base
    in isolation. Not a substitute for exercising
    dependencies.get_user_drive_storage itself once something actually
    calls it (e.g. a future per-user upload route)."""
    if store is None:
        raise HTTPException(status_code=503, detail="multi-tenant Drive isn't configured on this server")
    record = await store.get(google_user_id)
    if record is None:
        raise HTTPException(status_code=404, detail="no Drive connection found for this account")
    return {"connected": True, "email": record.email, "root_folder_id": record.root_folder_id}


@router.get("/picker-token")
async def picker_token(
    config: Settings = Depends(get_config),
    drive: DriveStorage = Depends(get_user_drive_storage),
):
    """A short-lived Google access token + Picker's developer_key, for
    the frontend to hand to Google's Picker widget (see
    frontend/features/drive-import/drive-import.js). Distinct from this
    route's own session-token auth: `get_user_drive_storage` already
    requires a valid `Authorization: Bearer <session_token>` (see
    dependencies.require_drive_user) to reach this at all — what it
    returns here is a *different*, Google-issued token scoped to
    drive.file, since that's what Picker itself needs to talk to Google
    directly from the browser. Google, not this server, is what
    actually enforces what that token can touch.

    404s via get_user_drive_storage if this account hasn't connected
    Drive yet (no row in user_drive_credentials) — same as every other
    route built on that dependency."""
    if not config.google_picker_api_key:
        raise HTTPException(status_code=503, detail="GOOGLE_PICKER_API_KEY isn't configured on this server")
    access_token = await run_in_threadpool(drive.get_access_token)
    return {"access_token": access_token, "developer_key": config.google_picker_api_key}


@router.delete("/disconnect")
async def disconnect(
    google_user_id: str = Depends(require_drive_user),
    store: Optional[DriveCredentialsStore] = Depends(get_drive_credentials_store),
):
    """Removes our copy of the credential — doesn't revoke it at
    Google's end (the user can also do that themselves from
    myaccount.google.com/permissions)."""
    if store is None:
        raise HTTPException(status_code=503, detail="multi-tenant Drive isn't configured on this server")
    await store.delete(google_user_id)
    return {"disconnected": True}
