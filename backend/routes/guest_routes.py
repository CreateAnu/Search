"""Guest / demo-mode session issuance — POST /auth/guest/session only.
See GUEST_DEMO_MODE_PLAN.md §3.2.

Deliberately the thinnest possible auth flow in this app: no OAuth
consent screen, no `state`/CSRF cookie dance, no popup+postMessage
handshake (contrast routes/signin_routes.py and
routes/drive_auth_routes.py) — there's no third party to redirect
through, so this is just a same-tab `fetch()` that hands back a
short-lived, role="guest" bearer token straight away. No cookie either:
unlike a real sign-in, a guest session isn't meant to survive a fresh
tab or a page reload days later — see dependencies.build_guest_tenant_context's
docstring on why there's nothing worth persisting for one at all.
"""
from __future__ import annotations

from fastapi import APIRouter, Depends, HTTPException

from config import Settings
from dependencies import get_config, mint_guest_session_token

router = APIRouter(prefix="/auth/guest", tags=["guest"])


@router.post("/session")
def guest_session(config: Settings = Depends(get_config)):
    """Mints a fresh guest-role token scoped to config.demo_dataset_id
    (see dependencies.build_guest_tenant_context) — no body, no user
    identity of any kind. 503s the same way every other optional flow
    in this app fails closed when its config isn't set — see
    config.Settings.guest_mode_configured: guest_mode_enabled alone
    isn't enough, the token secret must also have been changed from
    its dev default."""
    if not config.guest_mode_configured:
        raise HTTPException(status_code=503, detail="guest/demo mode isn't enabled on this server")
    token = mint_guest_session_token(config)
    return {"session_token": token, "token_type": "Bearer"}
