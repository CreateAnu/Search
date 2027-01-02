"""Auto description + the per-photo/per-document description field
(/descriptions/*). Thin, per this codebase's routes/controllers split —
the logic is in services/description_service.py.

Every route is tenant-scoped through get_tenant_context: the dataset is
`context.tenant.default_dataset_id`, never a client-supplied id, and a
guest session has no tenant so it can't reach any of this.

  GET  /descriptions/settings        {configured, enabled, max_words, extra_context, extra_context_max}
  PUT  /descriptions/context         {"text"}  the user's own instructions for descriptions
  PUT  /descriptions/settings        {"enabled": bool}
  GET  /descriptions/albums          {albums, doc_folders}, each with total / already-described counts
  POST /descriptions/start           {"folders": [...], "doc_folders": [...]}  -> starts the background job
  POST /descriptions/pause           stop after the photo in progress
  GET  /descriptions/progress        the job's counters / error
  PUT  /descriptions/item            {"kind": "image"|"doc", "id", "text"} typed description
  POST /descriptions/item/describe   {"id", "kind"?: "image"|"doc"} AI-describe one photo / summarise one document now
"""
from __future__ import annotations

import asyncio
from typing import Optional

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import JSONResponse

from config import Settings
from dependencies import (
    build_drive_storage_for_connection, get_config, get_describe_jobs, get_description_service,
    get_sessions, get_tenancy_store, get_tenant_context,
)
from routes._request_json import json_body
from services.cloudflare_vision import (
    DAILY_LIMIT_MESSAGE, DailyLimitReachedError, DescribeAuthError, DescribeError, DescribeNoTextError,
    DescribeNotConfiguredError,
)
from services.dataset_session import DatasetSessionManager
from services.description_context import MAX_EXTRA_CHARS
from services.description_service import (
    SOURCE_AI, SOURCE_USER, DescribeJobAlreadyRunningError, DescribeJobStore, DescriptionService,
)
from services.drive_storage import DriveStorage
from services.tenancy.tenancy_service import TenantContext
from services.tenancy.tenancy_store import TenancyStore

router = APIRouter(prefix="/descriptions", tags=["descriptions"])

_NO_STORE = {"Cache-Control": "no-store"}
_MAX_FOLDERS = 500
_NOT_CONFIGURED = "Auto description isn't set up on this server yet."

# Holds a strong reference to each running job's Task (an unreferenced
# asyncio Task can be garbage-collected mid-run) — see the same note in
# routes/drive_import_routes.py.
_background_jobs: set[asyncio.Task] = set()


def _error(message: str, status: int, code: Optional[str] = None) -> JSONResponse:
    body = {"error": message}
    if code:
        body["error_code"] = code
    return JSONResponse(body, status_code=status, headers=_NO_STORE)


def _service(service: Optional[DescriptionService]) -> DescriptionService:
    if service is None:
        raise HTTPException(status_code=503, detail="sign-in isn't configured on this server")
    return service


async def _drive_or_none(
    context: TenantContext = Depends(get_tenant_context),
    config: Settings = Depends(get_config),
    store: Optional[TenancyStore] = Depends(get_tenancy_store),
) -> Optional[DriveStorage]:
    """The tenant's Drive if connected, else None (photos stored some
    other way don't need it) — unlike get_user_drive_storage, which 404s
    when there is no connection."""
    if store is None:
        return None
    record = await store.get_drive_connection(context.tenant.id)
    if record is None or not record.root_folder_id:
        return None
    return build_drive_storage_for_connection(config, store, record)


def _folder_list(value) -> Optional[list]:
    """A cleaned, de-duplicated list of folder names; [] when absent;
    None when malformed."""
    if value is None:
        return []
    if (not isinstance(value, list) or len(value) > _MAX_FOLDERS
            or not all(isinstance(f, str) and f.strip() for f in value)):
        return None
    return list(dict.fromkeys(f.strip() for f in value))


def _describe_error_response(exc: DescribeError) -> JSONResponse:
    if isinstance(exc, DailyLimitReachedError):
        return _error(str(exc), 429, exc.code)
    if isinstance(exc, DescribeNotConfiguredError):
        return _error(str(exc), 503, exc.code)
    if isinstance(exc, DescribeNoTextError):
        return _error(str(exc), 422, exc.code)
    if isinstance(exc, DescribeAuthError):
        return _error(str(exc), 502, exc.code)
    return _error(str(exc), 502, exc.code)


@router.get("/settings")
async def get_settings(
    context: TenantContext = Depends(get_tenant_context),
    service: Optional[DescriptionService] = Depends(get_description_service),
):
    service = _service(service)
    enabled = await service.is_enabled(context.tenant.id)
    return JSONResponse(
        {"configured": service.configured, "enabled": enabled, "max_words": service.max_words,
         "extra_context": await service.get_extra_context(context.tenant.id),
         "extra_context_max": MAX_EXTRA_CHARS},
        headers=_NO_STORE,
    )


@router.put("/context")
async def put_context(
    request: Request,
    context: TenantContext = Depends(get_tenant_context),
    service: Optional[DescriptionService] = Depends(get_description_service),
):
    """Body: {"text": "..."} — the user's own instructions for how their
    descriptions are written. One text per user, applied to everything they
    describe from then on. Empty clears it."""
    service = _service(service)
    data = await json_body(request)
    text = data.get("text", "")
    if not isinstance(text, str):
        return _error('"text" must be text', 400)
    if len(text.strip()) > MAX_EXTRA_CHARS:
        return _error(f"Keep it to {MAX_EXTRA_CHARS} characters or fewer.", 400)
    saved = await service.set_extra_context(context.tenant.id, text)
    return JSONResponse({"extra_context": saved}, headers=_NO_STORE)


@router.put("/settings")
async def put_settings(
    request: Request,
    context: TenantContext = Depends(get_tenant_context),
    service: Optional[DescriptionService] = Depends(get_description_service),
):
    service = _service(service)
    data = await json_body(request)
    if not isinstance(data.get("enabled"), bool):
        return _error('"enabled" must be true or false', 400)
    await service.set_enabled(context.tenant.id, data["enabled"])
    return JSONResponse({"configured": service.configured, "enabled": data["enabled"]}, headers=_NO_STORE)


@router.get("/albums")
async def list_albums(
    context: TenantContext = Depends(get_tenant_context),
    service: Optional[DescriptionService] = Depends(get_description_service),
    sessions: DatasetSessionManager = Depends(get_sessions),
):
    service = _service(service)
    bundle = await sessions.get_or_build(context.tenant.default_dataset_id)
    return JSONResponse(
        {"albums": await service.list_albums(bundle), "doc_folders": await service.list_doc_folders(bundle)},
        headers=_NO_STORE,
    )


@router.post("/start")
async def start_job(
    request: Request,
    context: TenantContext = Depends(get_tenant_context),
    service: Optional[DescriptionService] = Depends(get_description_service),
    sessions: DatasetSessionManager = Depends(get_sessions),
    job_store: DescribeJobStore = Depends(get_describe_jobs),
    drive: Optional[DriveStorage] = Depends(_drive_or_none),
):
    """Body: {"folders": ["Album A"], "doc_folders": ["Bills"]} — photo
    albums and/or document folders (either list may be empty, not both).
    Photos run first, in the order given, each item one at a time. 409 if
    a job is already running."""
    service = _service(service)
    if not service.configured:
        return _error(_NOT_CONFIGURED, 503, "not_configured")
    if not await service.is_enabled(context.tenant.id):
        return _error("Turn on Auto description first.", 409, "disabled")

    data = await json_body(request)
    folders = _folder_list(data.get("folders"))
    doc_folders = _folder_list(data.get("doc_folders"))
    if folders is None or doc_folders is None or not (folders or doc_folders):
        return _error("Choose at least one album or document folder.", 400)

    if await service.daily_limit_reached():
        return _error(DAILY_LIMIT_MESSAGE, 429, "daily_limit")

    bundle = await sessions.get_or_build(context.tenant.default_dataset_id)
    plan = await service.plan_job(bundle, folders)
    doc_plan = await service.plan_doc_job(bundle, doc_folders)
    total = sum(len(items) for _, items in plan) + sum(len(items) for _, items in doc_plan)
    try:
        status = job_store.start(
            context.tenant.id, context.tenant.default_dataset_id, total, len(plan) + len(doc_plan),
        )
    except DescribeJobAlreadyRunningError as exc:
        return _error(str(exc), 409, "running")

    if total == 0:
        status.done = True
    else:
        task = asyncio.create_task(service.run_job(bundle, drive, plan, status, doc_plan))
        _background_jobs.add(task)
        task.add_done_callback(_background_jobs.discard)
    return JSONResponse(status.to_dict(), headers=_NO_STORE)


@router.post("/pause")
async def pause_job(
    context: TenantContext = Depends(get_tenant_context),
    job_store: DescribeJobStore = Depends(get_describe_jobs),
):
    stopped = job_store.request_pause(context.tenant.id)
    return JSONResponse({"pausing": stopped}, headers=_NO_STORE)


@router.get("/progress")
async def progress(
    context: TenantContext = Depends(get_tenant_context),
    job_store: DescribeJobStore = Depends(get_describe_jobs),
):
    status = job_store.get(context.tenant.id)
    if status is None:
        return JSONResponse({"idle": True, "running": False}, headers=_NO_STORE)
    return JSONResponse(status.to_dict(), headers=_NO_STORE)


@router.put("/item")
async def put_item(
    request: Request,
    context: TenantContext = Depends(get_tenant_context),
    service: Optional[DescriptionService] = Depends(get_description_service),
    sessions: DatasetSessionManager = Depends(get_sessions),
):
    """Body: {"kind": "image" | "doc", "id": <photo id | document file_id>,
    "text": "..."}. Empty text clears the description. Works whether or
    not Cloudflare is configured — typing a description needs no AI."""
    service = _service(service)
    data = await json_body(request)
    kind, item_id, text = data.get("kind"), data.get("id"), data.get("text", "")
    if kind not in ("image", "doc") or not isinstance(item_id, str) or not item_id:
        return _error('Body needs "kind" ("image" or "doc") and "id".', 400)
    if not isinstance(text, str) or len(text) > 5000:
        return _error('"text" must be a string.', 400)
    bundle = await sessions.get_or_build(context.tenant.default_dataset_id)
    if kind == "image":
        saved = await service.set_image_description(bundle, item_id, text, SOURCE_USER)
    else:
        saved = await service.set_doc_description(bundle, item_id, text, SOURCE_USER)
    return JSONResponse({"description": saved, "source": SOURCE_USER if saved else ""}, headers=_NO_STORE)


@router.post("/item/describe")
async def describe_item(
    request: Request,
    context: TenantContext = Depends(get_tenant_context),
    service: Optional[DescriptionService] = Depends(get_description_service),
    sessions: DatasetSessionManager = Depends(get_sessions),
    drive: Optional[DriveStorage] = Depends(_drive_or_none),
):
    """Body: {"id": <photo id or document file_id>, "kind": "image" (default)
    | "doc"}. Describes one photo — or summarises one document — with the
    AI right now (the "Describe with AI" button). Never overwrites an
    existing description."""
    service = _service(service)
    if not service.configured:
        return _error(_NOT_CONFIGURED, 503, "not_configured")
    if not await service.is_enabled(context.tenant.id):
        return _error("Turn on Auto description first.", 409, "disabled")
    data = await json_body(request)
    item_id, kind = data.get("id"), data.get("kind", "image")
    if not isinstance(item_id, str) or not item_id or kind not in ("image", "doc"):
        return _error('Body needs "id" (and "kind" of "image" or "doc").', 400)
    bundle = await sessions.get_or_build(context.tenant.default_dataset_id)
    try:
        if kind == "doc":
            text = await service.describe_doc(bundle, item_id, only_if_empty=True, tenant_id=context.tenant.id)
        else:
            text = await service.describe_image(
                bundle, item_id, drive, only_if_empty=True, tenant_id=context.tenant.id,
            )
    except DescribeError as exc:
        return _describe_error_response(exc)
    return JSONResponse({"description": text, "source": SOURCE_AI}, headers=_NO_STORE)
