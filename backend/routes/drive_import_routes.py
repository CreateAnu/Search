"""On-demand indexing/upload of existing Google Drive files (POST /import,
/import-folder, /import-root, GET /folder-check, /import-progress) — pull
files selected client-side via the frontend's Picker widget (see GET
/auth/google/picker-token and frontend/features/drive-import/
drive-import.js) — a single picked folder, or a whole picked root with
subfolders — into the signed-in tenant's own dataset, right now, once.
An explicit action the tenant triggers themselves.

Thin per this codebase's routes/controllers split, same as
routes/drive_auth_routes.py — the actual logic lives in
controllers/drive_import_controller.py; see that module's docstring for
why this is a separate, tenant-safe path rather than a variant of
controllers/admin_controller.upload_images.

Gated by dependencies.get_tenant_context — a signed-in tenant, not the
old require_drive_user (see V2_MULTI_TENANCY_PLAN.md Step 5: a Drive
connection now requires an already-authenticated tenant, never stands
alone as its own login). get_user_drive_storage already depends on
get_tenant_context internally — FastAPI caches dependency results per
request, so declaring `context` here too doesn't re-verify the token a
second time, just gives this route the TenantContext
get_user_drive_storage already resolved, so it can read
context.tenant.default_dataset_id.
"""
from __future__ import annotations

import asyncio

from fastapi import APIRouter, Depends, Request
from fastapi.responses import JSONResponse

from config import Settings
from controllers import drive_import_controller
from dependencies import get_config, get_import_jobs, get_sessions, get_tenant_context, get_user_drive_storage
from routes._request_json import json_body
from services.dataset_session import DatasetSessionManager
from services.drive_storage import DriveStorage
from services.import_jobs import ImportJobAlreadyRunningError, ImportJobStore
from services.tenancy.tenancy_service import TenantContext
from utils.exceptions import ValidationError

router = APIRouter(prefix="/drive", tags=["drive-import"])

_NO_STORE_HEADERS = {"Cache-Control": "no-store"}

# Keeps a strong reference to each running import's asyncio.Task — without
# this, nothing in the process holds one once /import-folder's request
# handler returns, and an unreferenced Task is eligible for garbage
# collection mid-run (a well-known asyncio footgun: "fire and forget"
# needs somewhere to hold the "fire" part). Entries remove themselves via
# the done-callback added where each task is created below.
_background_import_tasks: set[asyncio.Task] = set()


@router.post("/import")
async def import_files(
    request: Request,
    sessions: DatasetSessionManager = Depends(get_sessions),
    config: Settings = Depends(get_config),
    drive: DriveStorage = Depends(get_user_drive_storage),
    context: TenantContext = Depends(get_tenant_context),
):
    """Body: {"folder_name": "...", "files": [{"file_id", "name",
    "url"}, ...]} — the shape frontend/features/drive-import/
    drive-import.js builds directly from Picker's own callback data.
    dataset_id is deliberately not read from the body at all — see
    controllers/drive_import_controller.py's module docstring; every
    import lands in context.tenant.default_dataset_id instead."""
    data = await json_body(request)
    folder_name = data.get("folder_name", "")
    files = data.get("files") or []
    try:
        result = await drive_import_controller.import_drive_files(
            config, sessions, drive, context.tenant.default_dataset_id, folder_name, files,
        )
    except ValidationError as exc:
        return JSONResponse({"error": str(exc)}, status_code=400, headers=_NO_STORE_HEADERS)
    return JSONResponse(result, headers=_NO_STORE_HEADERS)


@router.post("/import-documents")
async def import_documents(
    request: Request,
    sessions: DatasetSessionManager = Depends(get_sessions),
    config: Settings = Depends(get_config),
    drive: DriveStorage = Depends(get_user_drive_storage),
    context: TenantContext = Depends(get_tenant_context),
):
    """Document counterpart to POST /import above — same body shape
    ({"folder_name", "files": [{"file_id", "name", "url"}, ...]}, built
    by frontend/features/drive-import/drive-import.js's
    pickDriveDocuments), same dataset_id-from-context contract, calling
    controllers/drive_import_controller.import_drive_documents instead
    of import_drive_files."""
    data = await json_body(request)
    folder_name = data.get("folder_name", "")
    files = data.get("files") or []
    try:
        result = await drive_import_controller.import_drive_documents(
            config, sessions, drive, context.tenant.default_dataset_id, folder_name, files,
        )
    except ValidationError as exc:
        return JSONResponse({"error": str(exc)}, status_code=400, headers=_NO_STORE_HEADERS)
    return JSONResponse(result, headers=_NO_STORE_HEADERS)


@router.get("/folder-check")
async def folder_check(request: Request, drive: DriveStorage = Depends(get_user_drive_storage)):
    """Used by login.html's step 3 (see frontend login.js) right after a
    tenant picks an *existing* Drive folder (not one they just created,
    which is obviously empty) — lets that page decide whether there's
    anything worth showing an import/embedding progress screen for
    before it hands off to index.html."""
    folder_id = (request.query_params.get("folder_id") or "").strip()
    if not folder_id:
        return JSONResponse({"error": "folder_id is required"}, status_code=400, headers=_NO_STORE_HEADERS)
    files = await drive_import_controller.list_importable_files(drive, folder_id)
    return JSONResponse({"has_files": len(files) > 0, "file_count": len(files)}, headers=_NO_STORE_HEADERS)


@router.post("/import-folder")
async def import_folder(
    request: Request,
    sessions: DatasetSessionManager = Depends(get_sessions),
    config: Settings = Depends(get_config),
    drive: DriveStorage = Depends(get_user_drive_storage),
    context: TenantContext = Depends(get_tenant_context),
    job_store: ImportJobStore = Depends(get_import_jobs),
):
    """Body: {"folder_id", "folder_name"}. Starts importing *every*
    importable file in the folder as a background task and returns
    immediately with the freshly-started job's status (0 processed) —
    unlike POST /import above, this can easily be hundreds of files, far
    past any reasonable request timeout, so the actual work happens after
    this handler returns rather than inside it. See
    controllers/drive_import_controller.run_import_folder_job for the
    background work itself, and GET /import-progress below for how the
    frontend reads progress as it happens. 409s instead of starting a
    second overlapping job if one is already running for this tenant."""
    data = await json_body(request)
    folder_id = (data.get("folder_id") or "").strip()
    folder_name = data.get("folder_name", "")
    if not folder_id:
        return JSONResponse({"error": "folder_id is required"}, status_code=400, headers=_NO_STORE_HEADERS)

    files = await drive_import_controller.list_importable_files(drive, folder_id)
    try:
        status = job_store.start(context.tenant.id, context.tenant.default_dataset_id, total=len(files))
    except ImportJobAlreadyRunningError as exc:
        return JSONResponse({"error": str(exc)}, status_code=409, headers=_NO_STORE_HEADERS)

    if files:
        task = asyncio.create_task(
            drive_import_controller.run_import_folder_job(
                config, sessions, drive, context.tenant.default_dataset_id, folder_name, files, status,
            )
        )
        _background_import_tasks.add(task)
        task.add_done_callback(_background_import_tasks.discard)
    else:
        status.done = True

    return JSONResponse(status.to_dict(), headers=_NO_STORE_HEADERS)


@router.get("/import-progress")
async def import_progress(
    context: TenantContext = Depends(get_tenant_context), job_store: ImportJobStore = Depends(get_import_jobs),
):
    """Polled by index.html's boot sequence (see app.js) while a
    just-started folder import runs in the background — see POST
    /import-folder above. 404 once there's simply nothing to report
    (nobody's ever started an import for this tenant this server
    lifetime), which the frontend treats the same as "no import
    running", not an error to surface to the tenant."""
    status = job_store.get(context.tenant.id)
    if status is None:
        return JSONResponse({"error": "no import found"}, status_code=404, headers=_NO_STORE_HEADERS)
    return JSONResponse(status.to_dict(), headers=_NO_STORE_HEADERS)


@router.post("/import-root")
async def import_root(
    request: Request,
    sessions: DatasetSessionManager = Depends(get_sessions),
    config: Settings = Depends(get_config),
    drive: DriveStorage = Depends(get_user_drive_storage),
    context: TenantContext = Depends(get_tenant_context),
    job_store: ImportJobStore = Depends(get_import_jobs),
):
    """Body: {"folder_id", "folder_name"} — the root-folder counterpart
    to POST /import-folder above: every immediate subfolder becomes its
    own album (controllers/drive_import_controller.list_importable_tree),
    rather than one flat album for a single folder. This is the "index
    what I already have on Drive" action for a whole folder tree — an
    explicit, on-demand call a tenant makes themselves, same background-
    job-plus-progress-polling pattern as /import-folder (see GET
    /import-progress). 409s instead of starting a second overlapping job
    if one (from either this route or /import-folder) is already running
    for this tenant."""
    data = await json_body(request)
    folder_id = (data.get("folder_id") or "").strip()
    folder_name = (data.get("folder_name") or "").strip() or "Drive import"
    if not folder_id:
        return JSONResponse({"error": "folder_id is required"}, status_code=400, headers=_NO_STORE_HEADERS)

    albums = await drive_import_controller.list_importable_tree(drive, folder_id, folder_name)
    total = sum(len(album["files"]) for album in albums)
    try:
        status = job_store.start(
            context.tenant.id, context.tenant.default_dataset_id, total=total, trigger="manual",
        )
    except ImportJobAlreadyRunningError as exc:
        return JSONResponse({"error": str(exc)}, status_code=409, headers=_NO_STORE_HEADERS)

    if albums:
        task = asyncio.create_task(
            drive_import_controller.run_import_root_job(
                config, sessions, drive, context.tenant.default_dataset_id, albums, status,
            )
        )
        _background_import_tasks.add(task)
        task.add_done_callback(_background_import_tasks.discard)
    else:
        status.done = True

    return JSONResponse(status.to_dict(), headers=_NO_STORE_HEADERS)

