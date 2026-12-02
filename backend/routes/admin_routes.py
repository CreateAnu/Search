from __future__ import annotations

from pathlib import Path
from typing import List, Optional

from fastapi import APIRouter, Depends, File, Form, Header, HTTPException, Request, UploadFile
from fastapi.responses import FileResponse, JSONResponse

from config import Settings
# from controllers import admin_controller
from controllers.admin_controller import TooManyAttemptsError
from dependencies import get_config, get_drive_storage, get_sessions
from routes._request_json import json_body
from services.dataset_session import DatasetSessionManager
from services.drive_storage import DriveStorage
from utils.admin_auth import InvalidTokenError, verify_token
from utils.exceptions import ValidationError

router = APIRouter()

_STATIC_ADMIN_PAGE = Path(__file__).resolve().parent.parent / "static" / "admin" / "index.html"

# Headers applied to the login page itself: no framing (clickjacking on a
# login form is the classic case CSP frame-ancestors/X-Frame-Options exist
# for), no caching of what's effectively a credentials-entry page.
_ADMIN_PAGE_HEADERS = {
    "X-Frame-Options": "DENY",
    "Content-Security-Policy": "frame-ancestors 'none'",
    "X-Content-Type-Options": "nosniff",
    "Cache-Control": "no-store",
}
# Headers applied to the login/upload API responses: never cache a
# response that might carry a bearer token or upload result.
_NO_STORE_HEADERS = {"Cache-Control": "no-store"}


def _secrets_are_default(config: Settings) -> bool:
    """True while the operator hasn't actually configured admin auth —
    used to refuse (503) every /admin* route rather than silently running
    with a publicly-known password/secret. See config.py's admin_* fields
    and scripts/hash_admin_password.py."""
    token_is_default = config.admin_token_secret == "dev-only-secret-change-me"
    password_is_default = not config.admin_password_hash and config.admin_password == "changeme"
    return token_is_default or password_is_default


def _require_configured(config: Settings) -> None:
    if _secrets_are_default(config):
        raise HTTPException(
            status_code=503,
            detail=(
                "Admin panel isn't configured yet. Set ADMIN_PASSWORD_HASH "
                "(generate one with `python scripts/hash_admin_password.py`) and a "
                "unique ADMIN_TOKEN_SECRET in .env, then restart the server."
            ),
        )


def _verify_bearer(authorization: str, config: Settings) -> tuple[str, str]:
    """Shared by require_admin and require_role: pull the bearer token out
    of the header and verify it, returning (username, role). Raising
    HTTPException directly (rather than one of utils/exceptions.py's
    AppError subclasses) keeps this route-layer concern out of that
    business-logic exception hierarchy."""
    _require_configured(config)
    if not authorization.startswith("Bearer "):
        raise HTTPException(status_code=401, detail="missing bearer token")
    token = authorization[len("Bearer "):]
    try:
        return verify_token(token, config.admin_token_secret)
    except InvalidTokenError as exc:
        raise HTTPException(status_code=401, detail=str(exc))


def require_admin(authorization: str = Header(default=""), config: Settings = Depends(get_config)) -> str:
    """Dependency for routes that just need *any* valid logged-in caller,
    regardless of role — expects `Authorization: Bearer <token>`, the
    token issued by POST /admin/login."""
    username, _role = _verify_bearer(authorization, config)
    return username


def require_role(*allowed_roles: str):
    """Dependency factory for routes that need a specific role, not just
    "logged in" — e.g. upload, which should stay admin-only until it's
    been tested with a lower-privilege account. Every token issued today
    has role "admin" (see admin_controller.login), so require_role("admin")
    behaves identically to require_admin right now. Opening a route to a
    new role later is a one-line change to the allowed set passed in at
    that route's decorator — no change to the auth mechanism itself."""

    def _dependency(authorization: str = Header(default=""), config: Settings = Depends(get_config)) -> str:
        username, role = _verify_bearer(authorization, config)
        if role not in allowed_roles:
            raise HTTPException(status_code=403, detail="insufficient role for this action")
        return username

    return _dependency


def _client_key(request: Request) -> str:
    """Identifies the caller for login-lockout purposes. `request.client.host`
    is the socket peer address — not an X-Forwarded-For header, which a
    client could set to anything, since this app isn't known to sit behind
    a reverse proxy (see server.py: it binds and serves directly)."""
    return request.client.host if request.client else "unknown"


@router.get("/admin")
async def admin_page():
    return FileResponse(_STATIC_ADMIN_PAGE, headers=_ADMIN_PAGE_HEADERS)


@router.post("/admin/login")
async def admin_login(request: Request, config: Settings = Depends(get_config)):
    _require_configured(config)
    data = await json_body(request)
    try:
        result = admin_controller.login(config, data, _client_key(request))
    except TooManyAttemptsError as exc:
        retry_after = max(1, int(exc.retry_after_seconds))
        raise HTTPException(
            status_code=429,
            detail=f"too many failed attempts — try again in {retry_after}s",
            headers={"Retry-After": str(retry_after)},
        )
    except ValidationError as exc:
        return JSONResponse({"error": str(exc)}, status_code=400, headers=_NO_STORE_HEADERS)
    return JSONResponse(result, headers=_NO_STORE_HEADERS)


@router.post("/admin/upload/images")
async def admin_upload_images(
    dataset_id: str = Form(default=""),
    folder_name: str = Form(default=""),
    files: List[UploadFile] = File(...),
    sessions: DatasetSessionManager = Depends(get_sessions),
    config: Settings = Depends(get_config),
    drive_storage: Optional[DriveStorage] = Depends(get_drive_storage),
    # Admin-only for now by design — widen to e.g. require_role("admin", "contributor")
    # once a non-admin upload flow has been tested and is ready to roll out.
    _admin_username: str = Depends(require_role("admin")),
):
    try:
        result = await admin_controller.upload_images(
            config, sessions, dataset_id, folder_name, files, drive_storage=drive_storage,
        )
    except ValidationError as exc:
        return JSONResponse({"error": str(exc)}, status_code=400, headers=_NO_STORE_HEADERS)
    return JSONResponse(result, headers=_NO_STORE_HEADERS)


@router.post("/admin/upload/documents")
async def admin_upload_documents(
    dataset_id: str = Form(default=""),
    folder_name: str = Form(default=""),
    files: List[UploadFile] = File(...),
    sessions: DatasetSessionManager = Depends(get_sessions),
    config: Settings = Depends(get_config),
    # Same as admin_upload_images below: get_drive_storage returns None
    # rather than raising when Drive isn't configured, so
    # admin_controller.upload_documents is the one that fails closed with
    # a clear message — see its docstring for why documents now require
    # Drive too, the same as photos.
    drive_storage: Optional[DriveStorage] = Depends(get_drive_storage),
    _admin_username: str = Depends(require_role("admin")),
):
    try:
        result = await admin_controller.upload_documents(
            config, sessions, dataset_id, folder_name, files, drive_storage=drive_storage,
        )
    except ValidationError as exc:
        return JSONResponse({"error": str(exc)}, status_code=400, headers=_NO_STORE_HEADERS)
    return JSONResponse(result, headers=_NO_STORE_HEADERS)


@router.post("/admin/drive-sync")
async def admin_drive_sync(
    request: Request,
    sessions: DatasetSessionManager = Depends(get_sessions),
    # The single-tenant drive_storage — the same one admin_upload_images
    # writes to above (see get_drive_storage's own docstring). Deliberately
    # NOT get_user_drive_storage: that's the multi-tenant per-user Drive a
    # visitor connects via GET /auth/google/login for the Picker-import
    # feature (routes/drive_import_routes.py), a completely separate
    # account/dataset from the one this admin panel manages.
    drive_storage: Optional[DriveStorage] = Depends(get_drive_storage),
    _admin_username: str = Depends(require_role("admin")),
):
    data = await json_body(request)
    try:
        result = await admin_controller.sync_with_drive(
            sessions, data.get("dataset_id", ""), data.get("folder_name", ""), drive_storage=drive_storage,
        )
    except ValidationError as exc:
        return JSONResponse({"error": str(exc)}, status_code=400, headers=_NO_STORE_HEADERS)
    return JSONResponse(result, headers=_NO_STORE_HEADERS)


@router.post("/admin/calibrate-threshold")
async def admin_calibrate_threshold(
    request: Request,
    sessions: DatasetSessionManager = Depends(get_sessions),
    # Admin-only, matching the other /admin/* actions above — this reads
    # every embedding in the dataset (image_to_image_stats/text_to_image_stats
    # both call get_all_with_embeddings()), which isn't itself sensitive but
    # is real load, same reasoning as upload/sync being admin-gated.
    _admin_username: str = Depends(require_role("admin")),
):
    """The admin-panel equivalent of `python scripts/calibrate_threshold.py`
    (see that script's module docstring for the full explanation and the
    queries.json format `labeled_queries` mirrors) — surfaced here so
    re-calibrating SEARCH_IMAGE_THRESHOLD after a model swap doesn't
    require shell access to wherever the server is actually deployed.

    Body: {"dataset_id"?: str, "labeled_queries"?: {query: [file_id, ...]},
    "negatives_per_query"?: int, "seed"?: int}. `labeled_queries` is
    optional — omit it (or send {}) to get only the free same/different-folder
    proxy stats, same as running the CLI with no --queries flag.
    """
    data = await json_body(request)
    try:
        result = await admin_controller.calibrate_threshold(
            sessions,
            data.get("dataset_id", ""),
            data.get("labeled_queries"),
            negatives_per_query=int(data.get("negatives_per_query", 200)),
            seed=int(data.get("seed", 0)),
        )
    except ValidationError as exc:
        return JSONResponse({"error": str(exc)}, status_code=400, headers=_NO_STORE_HEADERS)
    return JSONResponse(result, headers=_NO_STORE_HEADERS)


@router.post("/admin/images/reclassify")
async def admin_reclassify_photo_to_document(
    request: Request,
    sessions: DatasetSessionManager = Depends(get_sessions),
    _admin_username: str = Depends(require_role("admin")),
):
    """Manually move one already-indexed photo into Documents — the
    admin-panel action for DOCUMENT_PHOTO_CLASSIFICATION_PLAN.md step 3,
    overriding the classifier's own judgment (or standing in for it
    entirely when SEARCH_DOC_PHOTO_CLASSIFICATION_ENABLED is off). See
    controllers/admin_controller.py's reclassify_photo_to_document for
    what this actually does.

    `file_id` (like every other file_id in this codebase — see e.g.
    /doc/view above) is sent in the JSON body rather than the URL path,
    since it's always `folder_name/filename` and so always contains a
    `/` that a URL path segment can't carry.

    Body: {"dataset_id"?: str, "file_id": str}
    """
    data = await json_body(request)
    try:
        result = await admin_controller.reclassify_photo_to_document(
            sessions, data.get("dataset_id", ""), data.get("file_id", ""),
        )
    except ValidationError as exc:
        return JSONResponse({"error": str(exc)}, status_code=400, headers=_NO_STORE_HEADERS)
    return JSONResponse(result, headers=_NO_STORE_HEADERS)


@router.post("/admin/documents/reclassify")
async def admin_reclassify_document_to_photo(
    request: Request,
    sessions: DatasetSessionManager = Depends(get_sessions),
    _admin_username: str = Depends(require_role("admin")),
):
    """The reverse of POST /admin/images/reclassify above — moves a
    converted document back into Photos. Only works on a document whose
    `source_type == "photo"` (see controllers/admin_controller.py's
    reclassify_document_to_photo and services/document_photo_router.py's
    revert_to_photo for the ValidationError this returns as a 400
    otherwise).

    Body: {"dataset_id"?: str, "file_id": str}
    """
    data = await json_body(request)
    try:
        result = await admin_controller.reclassify_document_to_photo(
            sessions, data.get("dataset_id", ""), data.get("file_id", ""),
        )
    except ValidationError as exc:
        return JSONResponse({"error": str(exc)}, status_code=400, headers=_NO_STORE_HEADERS)
    return JSONResponse(result, headers=_NO_STORE_HEADERS)
