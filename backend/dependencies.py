"""Shared FastAPI dependencies — how routes reach the long-lived objects
built once in app.py's lifespan (the Postgres pool, DatasetSessionManager,
MediaService, embedding-provider device/model info).

Mirrors AGENTS.md Sec.4's dependency-injection pattern: the lifespan is
the only place these are *constructed* (the AsyncConnectionPool must be
opened inside the event loop that will actually serve requests — see
app.py's `lifespan` for why), and every route pulls them back off
`request.app.state` via `Depends(...)` instead of closing over them at
router-creation time.
"""
from __future__ import annotations

import asyncio
from datetime import datetime, timezone
from typing import Optional, Tuple

from fastapi import Depends, Header, HTTPException, Query, Request
from google.oauth2.credentials import Credentials

from config import Settings
from controllers.signin_controller import verify_signin_session
from services.dataset_registry import DatasetRegistry
from services.dataset_session import DatasetSessionManager
from services.drive_credentials_store import DriveCredentialsStore
from services.drive_storage import DRIVE_FILE_SCOPES, DriveStorage
from services.description_service import DescribeJobStore, DescriptionService
from services.import_jobs import ImportJobStore
from services.labels_store import LabelsStore
from services.media_service import MediaService
from services.tenancy.models import Tenant, User
from services.tenancy.tenancy_service import TenantContext, resolve_tenant_context
from services.tenancy.tenancy_store import TenancyStore
from utils.admin_auth import InvalidTokenError, issue_token, verify_token


def get_sessions(request: Request) -> DatasetSessionManager:
    return request.app.state.sessions


def get_media_service(request: Request) -> MediaService:
    return request.app.state.media_service


def get_import_jobs(request: Request) -> ImportJobStore:
    return request.app.state.import_jobs


def get_drive_storage(request: Request) -> Optional[DriveStorage]:
    """None when GOOGLE_OAUTH_TOKEN_FILE/GOOGLE_DRIVE_ROOT_FOLDER_ID
    aren't both set — see config.Settings.drive_configured. Routes that
    require Drive (POST /admin/upload/images) check for None themselves
    and fail closed with a clear error rather than silently falling back
    to local disk."""
    return request.app.state.drive_storage


def get_config(request: Request) -> Settings:
    return request.app.state.config


def get_dataset_registry(request: Request) -> DatasetRegistry:
    """The same DatasetRegistry instance app.py's lifespan builds and
    hands to DatasetSessionManager — stored separately on app.state too
    (see app.py) because tenancy_service.ensure_default_tenant_and_dataset
    needs to call registry.get_context() directly to materialize a new
    tenant's first dataset, independent of any active session."""
    return request.app.state.dataset_registry


def get_tenancy_store(request: Request) -> Optional[TenancyStore]:
    """None when TENANT_SESSION_TOKEN_SECRET/GOOGLE_OAUTH_SIGNIN_REDIRECT_URI
    etc. aren't set — see config.Settings.signin_configured. Routes that
    require sign-in check for None themselves and fail closed (503)
    rather than silently proceeding, same posture as
    get_drive_credentials_store above."""
    return getattr(request.app.state, "tenancy_store", None)


def get_description_service(request: Request) -> Optional[DescriptionService]:
    """None when sign-in isn't configured (the per-tenant on/off switch
    lives in a table that references tenants) — the /descriptions routes
    all go through get_tenant_context first, which 503s in that case, so
    this None check is defense in depth, same as get_labels_store."""
    return getattr(request.app.state, "description_service", None)


def get_describe_jobs(request: Request) -> DescribeJobStore:
    return request.app.state.describe_jobs


def get_labels_store(request: Request) -> Optional[LabelsStore]:
    """None under the same condition as get_tenancy_store above
    (config.signin_configured is False) — app.py's lifespan only ever
    builds a LabelsStore alongside the TenancyStore it depends on (see
    services/labels_store.py's own docstring on why that ordering
    matters). Routes that need labels (routes/tenant_storage_routes.py's
    four label routes) still go through get_tenant_context first, which
    itself already 503s for a signed-in-not-configured deployment —
    controllers/label_controller.py's _require_store is defense in
    depth on top of that, not the primary guard."""
    return getattr(request.app.state, "labels_store", None)


def require_tenant_user(
    authorization: str = Header(default=""), config: Settings = Depends(get_config),
) -> str:
    """Dependency for routes that need a signed-in tenant user — expects
    `Authorization: Bearer <token>`, the token issued by
    GET /auth/signin/callback. Mirrors routes/admin_routes.py's
    require_admin shape (same bearer-token pattern), just against
    tenant_session_token_secret/verify_signin_session instead of
    admin_token_secret/verify_token, so a sign-in session and an admin
    token are never interchangeable — see
    controllers/signin_controller._SESSION_ROLE.

    Returns the user_id the token was issued for — routes that need the
    full TenantContext (tenant id, default_dataset_id) should depend on
    get_tenant_context below instead, which wraps this."""
    if not authorization.startswith("Bearer "):
        raise HTTPException(status_code=401, detail="missing bearer token — visit /auth/signin/login")
    token = authorization[len("Bearer "):]
    try:
        return verify_signin_session(token, config)
    except InvalidTokenError as exc:
        raise HTTPException(status_code=401, detail=str(exc))


# ── guest / demo mode (see GUEST_DEMO_MODE_PLAN.md §3.2) ────────────────
# A third utils/admin_auth token role, alongside "admin" (routes/
# admin_routes.py) and "tenant_user" (_SESSION_ROLE above) — never
# confusable with either: it's signed with its own secret
# (config.guest_session_token_secret) and resolves to a synthetic,
# DB-free TenantContext instead of a real stored user/tenant.
_GUEST_ROLE = "guest"


def build_guest_tenant_context(config: Settings) -> TenantContext:
    """The entire "identity" a guest session has — no Postgres row
    anywhere (see config.py's demo_dataset_id comment: no PII, nothing
    to clean up). Every read this context flows into resolves against
    config.demo_dataset_id, the one dataset seeded ahead of time for
    guests to browse."""
    now = datetime.now(timezone.utc)
    return TenantContext(
        user=User(id="guest", email="", created_at=now),
        tenant=Tenant(id="guest", name="Demo", default_dataset_id=config.demo_dataset_id, created_at=now),
        is_guest=True,
    )


def mint_guest_session_token(config: Settings) -> str:
    """routes/guest_routes.py's POST /auth/guest/session is the only
    caller — mints a fresh role="guest" token, TTL/secret both from
    config, exactly like mint_media_ticket below mints its own
    narrowly-scoped role."""
    return issue_token(
        username="guest", secret=config.guest_session_token_secret,
        ttl_minutes=config.guest_session_token_ttl_minutes, role=_GUEST_ROLE,
    )


def _try_verify_guest_token(token: str, config: Settings) -> bool:
    """True only for a well-formed, unexpired, role="guest" token AND
    guest mode actually configured on this deployment (see
    config.guest_mode_configured) — False for everything else,
    including a syntactically valid guest token when the feature is
    simply off. Never raises: every call site below falls through to
    its normal tenant-token handling on False, so a disabled feature
    fails exactly like an absent/foreign token would, not with an
    error that names a feature the caller never asked about."""
    if not config.guest_mode_configured:
        return False
    try:
        _, role = verify_token(token, config.guest_session_token_secret)
    except InvalidTokenError:
        return False
    return role == _GUEST_ROLE


async def get_tenant_context(
    user_id: str = Depends(require_tenant_user),
    store: Optional[TenancyStore] = Depends(get_tenancy_store),
) -> TenantContext:
    """See V2_MULTI_TENANCY_PLAN.md Step 4 — the one dependency every
    tenant-scoped route should use instead of trusting a caller-supplied
    dataset_id: `tenant = (await get_tenant_context(...)).tenant` and
    `tenant.default_dataset_id` is the only dataset_id that request is
    allowed to touch. 503s if sign-in isn't configured on this server at
    all; 401 propagates up from require_tenant_user for a missing/
    invalid/expired token."""
    if store is None:
        raise HTTPException(status_code=503, detail="sign-in isn't configured on this server")
    try:
        return await resolve_tenant_context(store, user_id)
    except ValueError as exc:
        # resolve_tenant_context raises ValueError for a user_id with no
        # matching row (shouldn't happen for a token that just verified
        # successfully, short of the user being deleted after the token
        # was issued) or a tenant somehow missing its dataset — either
        # way this is a real, if rare, server-side data problem, not a
        # malformed-request 400.
        raise HTTPException(status_code=500, detail=str(exc))


async def get_optional_tenant_context(
    request: Request,
    config: Settings = Depends(get_config),
    store: Optional[TenancyStore] = Depends(get_tenancy_store),
) -> Optional[TenantContext]:
    """Like get_tenant_context, but for routes that must keep working
    for callers who aren't signed in at all (the existing single-admin
    archival-tool flows this app started as — see
    V2_MULTI_TENANCY_PLAN.md's "Why this shape": everything there is
    additive, nothing below should break an unauthenticated deployment
    that never configured sign-in). Returns None — not a 401/503 —
    when no `Authorization` header is present, or sign-in isn't
    configured on this server at all. Still 401s on a *present but
    invalid* bearer token, same as get_tenant_context: a rejected auth
    attempt should never be silently treated the same as no attempt.

    See routes/dataset_routes.py's set_active_dataset for the one call
    site this exists for today (V2_MULTI_TENANCY_PLAN.md Step 4's
    "standing dataset_routes bug" fix): when a tenant session IS
    presented, the requested dataset_id(s) must be restricted to that
    tenant's own default_dataset_id; when none is presented, the route
    falls back to its original, unrestricted, session-wide behavior."""
    authorization = request.headers.get("authorization", "")
    if not authorization.startswith("Bearer ") or store is None:
        return None
    token = authorization[len("Bearer "):]
    try:
        user_id = verify_signin_session(token, config)
    except InvalidTokenError as exc:
        raise HTTPException(status_code=401, detail=str(exc))
    try:
        return await resolve_tenant_context(store, user_id)
    except ValueError as exc:
        raise HTTPException(status_code=500, detail=str(exc))


async def require_tenant_context(
    request: Request,
    config: Settings = Depends(get_config),
    store: Optional[TenancyStore] = Depends(get_tenancy_store),
) -> Optional[TenantContext]:
    """The enforcement half of the isolation fix in
    V2_MULTI_TENANCY_PLAN.md Step 4 — see get_optional_tenant_context
    above, which this supersedes for routes that actually touch tenant
    data (search/index/album/document/drive-import). The difference:
    that dependency treats "no token presented" the same as "sign-in
    isn't configured at all" and lets the request through unauthenticated
    either way — which is exactly how one tenant's dataset could end up
    in another's results (an unscoped request falls back to whichever
    dataset(s) happen to be globally "active" on this server process —
    see services/dataset_session.py's module docstring — not to "no
    dataset", and nothing stopped a different signed-in tenant's own
    connect/import flow from having added their dataset to that same
    global active set first). This dependency instead:

    - Returns None ONLY when sign-in isn't configured on this deployment
      at all (config.signin_configured is False / store is None) —
      preserves the old, single-admin, unauthenticated archival-tool
      behavior for deployments that never set up OAuth, per
      V2_MULTI_TENANCY_PLAN.md's "everything below is additive" promise.
    - Once sign-in IS configured, a missing or invalid bearer token 401s
      instead of silently falling back to open/shared behavior — there is
      no more "signed-in tenants get isolation, anonymous callers get the
      old global pool" middle ground on routes that use this.

    Callers that get None back should keep behaving exactly as before
    this dependency existed (client-supplied dataset_id, or the
    session-wide active set); callers that get a TenantContext back
    should force every dataset_id they touch to
    context.tenant.default_dataset_id, ignoring anything the client
    supplied — see controllers/request_helpers.py's tenant_context param.

    Also accepts a guest-role token (see GUEST_DEMO_MODE_PLAN.md §3.2),
    resolving it to the synthetic context build_guest_tenant_context
    returns instead of a real stored tenant — this is what makes every
    route already depending on this function (search/album/document,
    plus routes/index_routes.py) work for a guest with zero further
    changes to those files. Routes here that must stay write-blocked
    for a guest specifically (index_routes.py's four indexing
    endpoints) should depend on require_non_guest_optional below
    instead of this function directly.
    """
    if not config.signin_configured or store is None:
        return None
    authorization = request.headers.get("authorization", "")
    if not authorization.startswith("Bearer "):
        raise HTTPException(status_code=401, detail="sign-in required — visit GET /auth/signin/login")
    token = authorization[len("Bearer "):]
    if _try_verify_guest_token(token, config):
        return build_guest_tenant_context(config)
    try:
        user_id = verify_signin_session(token, config)
    except InvalidTokenError as exc:
        raise HTTPException(status_code=401, detail=str(exc))
    try:
        return await resolve_tenant_context(store, user_id)
    except ValueError as exc:
        raise HTTPException(status_code=500, detail=str(exc))


async def get_tenant_or_guest_context(
    request: Request,
    config: Settings = Depends(get_config),
    store: Optional[TenancyStore] = Depends(get_tenancy_store),
) -> TenantContext:
    """get_tenant_context's guest-aware counterpart — see
    GUEST_DEMO_MODE_PLAN.md §3.2/§3.3. Exists for the one router that
    mixes reads and writes under get_tenant_context today
    (routes/tenant_storage_routes.py: list_labels/get_label are reads a
    guest should reach, upload/delete/move/apply_label are writes a
    guest never should) — its read endpoints should depend on this
    directly, its write endpoints on require_non_guest below instead,
    which wraps this and adds the 403.

    Never returns None: 503s exactly like get_tenant_context when
    sign-in isn't configured on this deployment at all (a guest session
    is meaningless without the real tenancy plumbing it borrows —
    Postgres, the labels store, etc. — so there's no unauthenticated
    fallback the way require_tenant_context's None-passthrough allows
    elsewhere); 401s for a missing, invalid, or expired token either
    way, real or guest."""
    if store is None:
        raise HTTPException(status_code=503, detail="sign-in isn't configured on this server")
    authorization = request.headers.get("authorization", "")
    if not authorization.startswith("Bearer "):
        raise HTTPException(
            status_code=401,
            detail="missing bearer token — visit /auth/signin/login, or POST /auth/guest/session for the demo",
        )
    token = authorization[len("Bearer "):]
    if _try_verify_guest_token(token, config):
        return build_guest_tenant_context(config)
    try:
        user_id = verify_signin_session(token, config)
    except InvalidTokenError as exc:
        raise HTTPException(status_code=401, detail=str(exc))
    try:
        return await resolve_tenant_context(store, user_id)
    except ValueError as exc:
        raise HTTPException(status_code=500, detail=str(exc))


def require_non_guest(context: TenantContext = Depends(get_tenant_or_guest_context)) -> TenantContext:
    """The real write boundary for a get_tenant_or_guest_context-gated
    route — see GUEST_DEMO_MODE_PLAN.md §3.3: frontend greying (locking
    upload/delete/move/label buttons) is UX, never security, and this is
    what actually enforces it server-side. 403s with a plain factual
    message, never a sign-up nudge — the plan is explicit that no CTA
    copy appears anywhere in guest mode."""
    if context.is_guest:
        raise HTTPException(status_code=403, detail="this action isn't available in the demo")
    return context


def require_non_guest_optional(
    context: Optional[TenantContext] = Depends(require_tenant_context),
) -> Optional[TenantContext]:
    """require_non_guest's counterpart for routes built on
    require_tenant_context's Optional-passthrough contract rather than
    get_tenant_context's always-present one. Today this is only
    routes/index_routes.py's four indexing endpoints — a real write the
    plan's own §3.3 enumeration missed (it was built from
    lib/api-client.js's method list, and indexing isn't called from the
    frontend through that client), but one GUEST_DEMO_MODE_PLAN.md §3.1
    is explicit about: "guests never trigger indexing themselves."
    None passes through unchanged — an unconfigured deployment's
    existing unauthenticated behavior isn't a guest and should never be
    blocked here — and so does a real signed-in tenant; only a resolved
    guest context gets the same 403 require_non_guest gives."""
    if context is not None and context.is_guest:
        raise HTTPException(status_code=403, detail="this action isn't available in the demo")
    return context


# The "media_view" ticket — short-lived stand-in for a sign-in bearer
# token, for the one shape of request that can't carry an Authorization
# header at all: GET /doc/raw is loaded via a raw URL (a download
# <a href>, an <iframe src> for TXT/MD, and pdf.js's own internal
# fetch/XHR for PDF streaming), never through fetch(). Same fix, same
# reasoning, as controllers/drive_auth_controller.py's "drive_connect"
# ticket for GET /auth/google/login (also a raw-URL/popup navigation) —
# see that module's mint_connect_ticket docstring. Distinct role from
# every other token this app issues so a leaked ticket (URL, browser
# history, Referer, server log — all real exposure a query param has
# that a header doesn't) is never mistakable for, or usable as, a full
# ~7-day sign-in session.
_MEDIA_TICKET_ROLE = "media_view"
# A second, distinct role for a guest's ticket — see
# GUEST_DEMO_MODE_PLAN.md §3.5. Can't reuse _MEDIA_TICKET_ROLE: that
# role's user_id is a real tenant's id, resolved via
# resolve_tenant_context(store, user_id) below, and a guest has no DB
# row for that to look up (build_guest_tenant_context is synthetic —
# see its own docstring). Signed with the same
# config.tenant_session_token_secret as the real-tenant ticket (not
# guest_session_token_secret) since this is minted from an
# already-resolved get_tenant_or_guest_context call in
# routes/media_routes.py's doc_raw_ticket, not from the caller's raw
# guest session token directly — the guest secret never needed to reach
# this file at all.
_MEDIA_TICKET_GUEST_ROLE = "media_view_guest"
_MEDIA_TICKET_TTL_MINUTES = 30.0  # generous enough to page through a large
                                   # PDF or let a download finish, still far
                                   # short of a real session


def mint_media_ticket(config: Settings, user_id: str, is_guest: bool = False) -> str:
    """Reuses config.tenant_session_token_secret — the same secret an
    ordinary sign-in session is signed with — rather than adding a new
    .env var for what's now a narrowly-scoped, short-lived derivative of
    that same session. See routes/media_routes.py's POST /doc/raw-ticket,
    the only caller: the frontend trades its real bearer token for one of
    these (a real fetch(), so the header goes through fine) once per
    document-viewer open, then embeds *that* in the /doc/raw URL instead.

    is_guest=True mints the _MEDIA_TICKET_GUEST_ROLE variant instead
    (GUEST_DEMO_MODE_PLAN.md §3.5) — doc_raw_ticket passes this whenever
    the resolved caller (get_tenant_or_guest_context) turned out to be a
    guest, since a guest's user_id ("guest") isn't a real, resolvable
    tenant user and would otherwise 500 when require_tenant_context_or_ticket
    tried to look it up."""
    return issue_token(
        username=user_id, secret=config.tenant_session_token_secret,
        ttl_minutes=_MEDIA_TICKET_TTL_MINUTES,
        role=_MEDIA_TICKET_GUEST_ROLE if is_guest else _MEDIA_TICKET_ROLE,
    )


async def require_tenant_context_or_ticket(
    request: Request,
    ticket: str = Query(default=""),
    config: Settings = Depends(get_config),
    store: Optional[TenancyStore] = Depends(get_tenancy_store),
) -> Optional[TenantContext]:
    """require_tenant_context's twin for GET /doc/raw specifically — see
    mint_media_ticket above for why a plain Authorization header can't
    reach this route. Behaves exactly like require_tenant_context when an
    Authorization header IS present (the PDF-viewer's own /doc/view
    metadata fetch, or anyone hitting this route directly with curl —
    including the same guest-token branch require_tenant_context has, so
    a guest's own session token would work here too, though the app never
    actually sends one this way — see doc-viewer.js, which always goes
    through the ticket below instead); additionally accepts a `ticket`
    query param when no header is there — either the real-tenant
    _MEDIA_TICKET_ROLE mint_media_ticket issues (resolved via the store,
    same as before) or, per GUEST_DEMO_MODE_PLAN.md §3.5, the
    _MEDIA_TICKET_GUEST_ROLE variant, which resolves straight to
    build_guest_tenant_context(config) — never through the store, since a
    guest has no row there to resolve. Falls back to the same 401 as
    require_tenant_context when neither is present and sign-in is
    configured; same None-passthrough when sign-in isn't configured on
    this deployment at all."""
    if not config.signin_configured or store is None:
        return None
    authorization = request.headers.get("authorization", "")
    if authorization.startswith("Bearer "):
        token = authorization[len("Bearer "):]
        if _try_verify_guest_token(token, config):
            return build_guest_tenant_context(config)
        try:
            user_id = verify_signin_session(token, config)
        except InvalidTokenError as exc:
            raise HTTPException(status_code=401, detail=str(exc))
    elif ticket:
        try:
            user_id, role = verify_token(ticket, config.tenant_session_token_secret)
        except InvalidTokenError as exc:
            raise HTTPException(status_code=401, detail=str(exc))
        if role == _MEDIA_TICKET_GUEST_ROLE:
            return build_guest_tenant_context(config)
        if role != _MEDIA_TICKET_ROLE:
            raise HTTPException(status_code=401, detail=f"wrong ticket role for /doc/raw: {role!r}")
    else:
        raise HTTPException(status_code=401, detail="sign-in required — visit GET /auth/signin/login")
    try:
        return await resolve_tenant_context(store, user_id)
    except ValueError as exc:
        raise HTTPException(status_code=500, detail=str(exc))


def get_drive_credentials_store(request: Request) -> Optional[DriveCredentialsStore]:
    """None when multi-tenant Drive isn't configured — see
    config.Settings.multi_tenant_drive_configured. Distinct from
    get_drive_storage above: that one is the single, module-level
    app.state.drive_storage built once from GOOGLE_OAUTH_TOKEN_FILE;
    this is the per-user credential store routes/drive_auth_routes.py
    reads/writes."""
    return getattr(request.app.state, "drive_credentials_store", None)


def build_drive_storage_for_connection(
    config: Settings, store: TenancyStore, record,
) -> DriveStorage:
    """The credential-building half of get_user_drive_storage below,
    factored out so it can be built directly from an already-in-hand
    `DriveConnection` record, without needing a `Depends(get_tenant_context)`
    request context. get_user_drive_storage itself just resolves `record`
    (the request-scoped part) and calls this.

    Must run on the same event loop that will eventually await the
    coroutine _on_refresh schedules back onto it (asyncio.get_running_loop()
    below)."""
    credentials = Credentials(
        token=record.access_token, refresh_token=record.refresh_token,
        token_uri="https://oauth2.googleapis.com/token",
        client_id=config.google_oauth_web_client_id,
        client_secret=config.google_oauth_web_client_secret,
        scopes=DRIVE_FILE_SCOPES,
        # google-auth's Credentials.expiry is a naive UTC datetime by
        # convention (no tzinfo) — Postgres TIMESTAMPTZ round-trips as
        # tz-aware, so strip it going in; _on_refresh below re-attaches
        # UTC going back out. Mixing naive/aware here makes `.expired`
        # raise instead of just comparing wrong, so this isn't optional.
        expiry=record.expiry.replace(tzinfo=None) if record.expiry else None,
    )

    loop = asyncio.get_running_loop()
    connection_id = record.id

    def _on_refresh(refreshed: Credentials) -> None:
        """DriveStorage's HTTP calls — including the refresh that
        triggers this callback — all run inside run_in_threadpool's
        worker thread, not the event loop thread (see
        services/drive_storage.py's module docstring), so
        asyncio.create_task would fail here with no running loop on
        this thread. run_coroutine_threadsafe schedules the DB write
        back onto the loop actually serving the request instead;
        .result(...) blocks this worker thread (harmless — it's
        already in the background) until that write lands, so a failed
        persist raises here instead of vanishing silently."""
        future = asyncio.run_coroutine_threadsafe(
            store.update_drive_tokens(
                connection_id, access_token=refreshed.token,
                expiry=refreshed.expiry.replace(tzinfo=timezone.utc) if refreshed.expiry else None,
            ),
            loop,
        )
        future.result(timeout=10)

    return DriveStorage.from_credentials(credentials, record.root_folder_id, on_refresh=_on_refresh)


async def get_user_drive_storage(
    context: TenantContext = Depends(get_tenant_context),
    config: Settings = Depends(get_config),
    store: Optional[TenancyStore] = Depends(get_tenancy_store),
) -> DriveStorage:
    """Builds a per-request DriveStorage for the signed-in *tenant* — see
    services/tenancy/tenancy_store.py's drive_connections methods, which
    this reads from instead of the old, pre-tenancy
    services/drive_credentials_store.py (kept in place, unused, as a
    rollback reference — see get_drive_credentials_store above, likewise
    unused now). Requiring get_tenant_context here (not
    get_optional_tenant_context) means every caller of this dependency —
    GET /auth/google/picker-token, POST /drive/import — 401s for a
    signed-out visitor instead of silently doing nothing useful; see
    V2_MULTI_TENANCY_PLAN.md Step 5's definition of done.

    The actual credential/refresh-hook construction is
    build_drive_storage_for_connection above, shared with
    services/drive_sync_worker.py's periodic loop — this function's own
    job is just resolving `record` from the request's TenantContext.
    """
    if store is None:
        raise HTTPException(status_code=503, detail="sign-in isn't configured on this server")
    record = await store.get_drive_connection(context.tenant.id)
    if record is None or not record.root_folder_id:
        raise HTTPException(
            status_code=404,
            detail="no Drive connection found for this account — visit GET /auth/google/login",
        )
    return build_drive_storage_for_connection(config, store, record)


def get_device_info(request: Request) -> Tuple[str, str]:
    """(device, model_name) — reported by GET /status."""
    return request.app.state.device, request.app.state.model_name