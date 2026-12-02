"""Sign-in routes — /auth/signin/*. See V2_MULTI_TENANCY_PLAN.md Step 3.

Deliberately a separate router/prefix from routes/drive_auth_routes.py
(/auth/google/*) even though both eventually talk to Google — this is
the identity flow (openid email only), that one is the permission flow
(drive.file). See the plan doc's "Why this shape" for why they're kept
apart rather than merged into one /auth/google/* surface: bundling them
was the exact problem being fixed.

Same shape as routes/drive_auth_routes.py: a short-lived state cookie
set at /login and compared at /callback (standard OAuth CSRF
protection), session token handed back as a fragment redirect to
config.signin_frontend_callback_url when configured, else returned as
plain JSON — which is what makes this curl-able without a frontend at
all.
"""
from __future__ import annotations

from typing import Optional
from urllib.parse import quote

from fastapi import APIRouter, Cookie, Depends, HTTPException
from fastapi.responses import JSONResponse, RedirectResponse

from config import Settings
from controllers import signin_controller
from controllers.signin_controller import SignInCallbackError
from dependencies import get_config, get_dataset_registry, get_tenancy_store
from services.dataset_registry import DatasetRegistry
from services.tenancy.tenancy_store import TenancyStore
from utils.admin_auth import InvalidTokenError

router = APIRouter(prefix="/auth/signin", tags=["signin"])

# Short-lived, holds only a random CSRF state value — never a
# credential — mirrors routes/drive_auth_routes.py's _STATE_COOKIE
# exactly, just under its own name so a signin-flow state cookie and a
# Drive-flow state cookie (both could be in flight in the same browser)
# never collide.
_STATE_COOKIE = "signin_oauth_state"
_STATE_COOKIE_MAX_AGE_S = 600

# Long-lived, holds the *actual* session token — httpOnly so page JS
# never touches it (nothing to steal via XSS, nothing for a frontend
# dev to accidentally shove into localStorage). This is what lets a
# browser reload/reopen stay signed in: providers/tenancy-provider.js
# keeps its working copy of the token in memory only (see that file's
# header comment for why), and this cookie is purely how a fresh page
# load gets a copy of it back — GET /session below, not this cookie
# itself, is what the frontend actually reads from. Every
# Authorization: Bearer-header call site elsewhere in the app is
# unchanged; this cookie doesn't replace that, it just survives what
# an in-memory value can't.
_SESSION_COOKIE = "session_token"


def _session_cookie_kwargs(config: Settings) -> dict:
    return dict(
        httponly=True,
        samesite="lax",
        secure=config.google_oauth_signin_redirect_uri.startswith("https://"),
        max_age=int(config.tenant_session_token_ttl_minutes * 60),
        path="/auth/signin",
    )


def _require_signin_configured(config: Settings) -> None:
    if not config.signin_configured:
        raise HTTPException(
            status_code=503,
            detail=(
                "Sign-in isn't configured. Set GOOGLE_OAUTH_WEB_CLIENT_ID, "
                "GOOGLE_OAUTH_WEB_CLIENT_SECRET, GOOGLE_OAUTH_SIGNIN_REDIRECT_URI, and "
                "TENANT_SESSION_TOKEN_SECRET in .env — see V2_MULTI_TENANCY_PLAN.md Step 3."
            ),
        )


@router.get("/login")
def login(config: Settings = Depends(get_config)):
    """Redirects to Google's consent screen for openid+email only — no
    file-access prompt. Sets a short-lived state cookie, compared
    against the `state` Google echoes back to /callback."""
    _require_signin_configured(config)
    state = signin_controller.new_state_token()
    url = signin_controller.build_signin_url(config, state=state)
    redirect = RedirectResponse(url=url, status_code=307)
    redirect.set_cookie(
        _STATE_COOKIE, state, max_age=_STATE_COOKIE_MAX_AGE_S, httponly=True, samesite="lax",
        secure=config.google_oauth_signin_redirect_uri.startswith("https://"),
    )
    return redirect


def _frontend_redirect(config: Settings, *, token: str = "", error: str = "") -> Optional[RedirectResponse]:
    """Same popup-closing handoff pattern as
    routes/drive_auth_routes.py's _frontend_redirect. Returns None when
    signin_frontend_callback_url isn't set, so every call site below
    falls back to returning/raising JSON."""
    if not config.signin_frontend_callback_url:
        return None
    fragment = f"session_token={quote(token)}&token_type=Bearer" if token else f"error={quote(error)}"
    return RedirectResponse(url=f"{config.signin_frontend_callback_url}#{fragment}", status_code=307)


@router.get("/callback")
async def callback(
    code: str = "",
    state: str = "",
    signin_oauth_state: str = Cookie(default=""),
    config: Settings = Depends(get_config),
    tenancy_store: Optional[TenancyStore] = Depends(get_tenancy_store),
    registry: Optional[DatasetRegistry] = Depends(get_dataset_registry),
):
    _require_signin_configured(config)
    if tenancy_store is None or registry is None:
        raise HTTPException(status_code=503, detail="sign-in isn't configured on this server")

    if not code:
        error = "missing 'code' from Google"
        redirect = _frontend_redirect(config, error=error)
        if redirect is not None:
            return redirect
        raise HTTPException(status_code=400, detail=error)

    if not state or not signin_oauth_state or state != signin_oauth_state:
        error = "invalid or expired OAuth state — start again at GET /auth/signin/login"
        redirect = _frontend_redirect(config, error=error)
        if redirect is not None:
            return redirect
        raise HTTPException(status_code=400, detail=error)

    try:
        session_token = await signin_controller.handle_signin_callback(
            config, tenancy_store, registry, code=code,
        )
    except SignInCallbackError as exc:
        redirect = _frontend_redirect(config, error=str(exc))
        if redirect is not None:
            return redirect
        raise HTTPException(status_code=502, detail=str(exc))

    # Same token, two homes: the fragment/postMessage handoff below is
    # what the popup flow in tenancy-provider.js actually uses moment-to
    # -moment (unchanged); this cookie is the one that's still there on
    # the *next* page load, which the fragment never was.
    response = _frontend_redirect(config, token=session_token)
    if response is None:
        response = JSONResponse({"session_token": session_token, "token_type": "Bearer"})
    response.set_cookie(_SESSION_COOKIE, session_token, **_session_cookie_kwargs(config))
    return response


@router.get("/session")
def session(
    config: Settings = Depends(get_config),
    session_token: str = Cookie(default="", alias=_SESSION_COOKIE),
):
    """Silent "am I still signed in?" check for a fresh page load — the
    counterpart to the in-memory-only token design in
    providers/tenancy-provider.js. The frontend calls this once on boot
    (credentials: 'include') whenever it doesn't already have a token
    from the URL fragment; a valid _SESSION_COOKIE hands the same token
    back so tenancyManager can adopt it exactly like a fresh sign-in,
    without popping the Google consent screen again. 401 (not a
    redirect) — this is a background fetch(), never a page navigation."""
    _require_signin_configured(config)
    if not session_token:
        raise HTTPException(status_code=401, detail="not signed in")
    try:
        signin_controller.verify_signin_session(session_token, config)
    except InvalidTokenError as exc:
        raise HTTPException(status_code=401, detail=str(exc))
    return {"session_token": session_token, "token_type": "Bearer"}


@router.post("/logout")
def logout(config: Settings = Depends(get_config)):
    """Clears _SESSION_COOKIE. Doesn't require/verify the cookie first —
    signing out an already-expired or already-cleared session should
    still succeed rather than 401 (the caller's *goal*, an absent
    cookie, is already true)."""
    response = JSONResponse({"ok": True})
    response.delete_cookie(_SESSION_COOKIE, path="/auth/signin")
    return response
