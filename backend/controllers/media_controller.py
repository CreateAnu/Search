"""Dataset-agnostic media controllers — filepaths passed in are already absolute.

MediaService stays synchronous (plain PIL/base64/file-read work,
plus blocking Drive REST calls for a Drive-backed record) — it's simple,
reusable from anywhere, and doesn't touch Chroma. Since it runs inside
async FastAPI routes, each call here is offloaded to a worker thread via
`run_in_threadpool` so a large image/PDF read (local or from Drive) never
blocks the event loop.
"""
from __future__ import annotations

import base64
from typing import Optional

import asyncio

from fastapi.concurrency import run_in_threadpool

from config import Settings
from dependencies import get_user_drive_storage
from services.catalog import RecordCatalog
from services.dataset_registry import DatasetRegistry
from services.drive_storage import DriveRangeResult, DriveStorage
from services.media_service import DriveDocSource, LocalDocSource, MediaService
from services.tenancy.tenancy_service import TenantContext
from services.tenancy.tenancy_store import TenancyStore
from utils.exceptions import NotFoundError


def decode_media_ref(token: str) -> str:
    """Inverse of the frontend's `encodeMediaRef` (lib/api-client.js) —
    GET /thumb/{token} and GET /full/{token} carry the file reference as
    a URL-safe base64 token in the path segment instead of a raw
    filepath, which is what these routes used before they were
    (deliberately, see CHANGES.md) turned into POST + JSON body: a raw
    Windows path (`C:\\Users\\...`) doesn't survive as a single URL path
    segment — the backslashes and the drive-letter colon both break
    Starlette's route matching / URL parsing — and even a POSIX path's
    `/` would fragment across multiple segments. Padding is stripped by
    the encoder (trailing `=` has no meaning in a path segment) and
    re-derived here.

    A malformed token decodes to "" rather than raising — that flows
    into `_authorize_filepath`/`MediaService`'s existing "not found"
    handling for an empty/unknown filepath, so a bad token looks
    identical to any other unauthorized or missing file instead of
    surfacing a distinct 400 that would confirm the token format to a
    prober."""
    padding = "=" * (-len(token) % 4)
    try:
        return base64.urlsafe_b64decode((token + padding).encode("ascii")).decode("utf-8")
    except Exception:
        return ""


def _authorize_filepath(filepath: str, tenant_context: Optional[TenantContext],
                         registry: DatasetRegistry, *, kind: str) -> None:
    """These routes used to trust `filepath` from the client outright —
    no auth dependency at all, so any caller who learned or guessed a
    path (local, or a Drive `drive://<file_id>` ref another tenant's
    import had produced) got the bytes back. `tenant_context` is None for
    the pre-tenancy single-admin/unauthenticated flow this app started
    as — behavior there is unchanged. Once signed in, `filepath` must
    appear as a value in *that tenant's own* image/doc catalog (the same
    file RecordCatalog's list/lookup routes already read — see
    services/catalog.py) before it's served; this is a whitelist, so it
    also closes off path-traversal / arbitrary-local-file attempts for
    free, not just cross-tenant Drive ids. Raises NotFoundError rather
    than a 403 on purpose — "not yours" and "doesn't exist" should look
    identical to the caller.

    kind="image" (GET /thumb, /full) checks *both* the image catalog and
    the doc catalog, not just the former: a document converted from a
    photo (services/document_photo_router.py's `convert`,
    DRIVE_LABELS_SELECTION_PLAN.md Issue 6) has its own `filepath`
    pointing straight at the original image, but its record only lives
    in the doc catalog — the image catalog record was removed the moment
    it converted (see that module's docstring). grid-view.js's
    loadDocImageThumb and doc-viewer.js's renderDoc call /thumb and
    /full for exactly these documents, reusing the image pipeline
    instead of the PDF one, so an "image" request has to be authorized
    against whichever catalog the filepath actually turns up in. kind=
    "document" (GET /doc/view, /doc/raw) still checks the doc catalog
    only — nothing under Documents needs the reverse (an ordinary photo
    served through the document pipeline)."""
    if tenant_context is None:
        return
    context = registry.get_context(tenant_context.tenant.default_dataset_id)
    catalog_files = (
        (context.image_catalog_file, context.doc_catalog_file) if kind == "image" else (context.doc_catalog_file,)
    )
    known_filepaths = {
        record.get("filepath")
        for catalog_file in catalog_files
        for record in RecordCatalog(catalog_file).load().values()
    }
    if not filepath or filepath not in known_filepaths:
        raise NotFoundError("not found")


async def _resolve_drive_override(
    filepath: str, tenant_context: Optional[TenantContext],
    config: Settings, tenancy_store: Optional[TenancyStore],
) -> Optional[DriveStorage]:
    """MediaService's own `self._drive` is the single, global
    app.state.drive_storage built from the operator's own
    GOOGLE_OAUTH_TOKEN_FILE — it has no access to a signed-in tenant's
    own Drive files (drive.file scope only grants access to files that
    tenant's own consent opened via Picker, see services/drive_storage.py).
    For a signed-in tenant viewing a Drive-backed record, this resolves
    *that tenant's own* DriveStorage instead — same helper
    routes/drive_import_routes.py already depends on, just called
    directly here since we only need it conditionally (a tenant viewing
    a local file shouldn't be forced through a Drive-connection check).
    Returns None (meaning "use MediaService's own configured default")
    for anyone not signed in, or for a local (non drive://) filepath."""
    if tenant_context is None or not filepath.startswith("drive://"):
        return None
    return await get_user_drive_storage(context=tenant_context, config=config, store=tenancy_store)


_HEAVY_SLOTS = 2                      # full / original copies: big pixel buffers + base64
_gates: dict = {}


def _gate(config: Settings, heavy: bool) -> asyncio.Semaphore:
    """Limits on photos being downloaded/decoded at once - one for thumbnails
    (`image_concurrency`), a smaller one for full-size copies. Waiting happens
    here (in the event loop), not in worker threads, so a burst of thumbnail
    requests can't use up the threads every other endpoint needs."""
    key = "heavy" if heavy else "thumb"
    if key not in _gates:
        _gates[key] = asyncio.Semaphore(_HEAVY_SLOTS if heavy else max(1, config.image_concurrency))
    return _gates[key]


async def _in_gate(config: Settings, fn, *args, heavy: bool = False):
    async with _gate(config, heavy):
        return await run_in_threadpool(fn, *args)


async def get_thumbnail(
    media_service: MediaService, data: dict, *, tenant_context: Optional[TenantContext],
    registry: DatasetRegistry, config: Settings, tenancy_store: Optional[TenancyStore],
) -> dict:
    filepath = (data.get("filepath") or "").strip()
    _authorize_filepath(filepath, tenant_context, registry, kind="image")
    cached = media_service.peek_thumbnail(filepath)      # after the access check, never before
    if cached is not None:
        return {"data": cached}
    drive_override = await _resolve_drive_override(filepath, tenant_context, config, tenancy_store)
    result = await _in_gate(config, media_service.get_thumbnail, filepath, drive_override)
    return {"data": result}


async def get_original_image(
    media_service: MediaService, data: dict, *, tenant_context: Optional[TenantContext],
    registry: DatasetRegistry, config: Settings, tenancy_store: Optional[TenancyStore],
) -> dict:
    filepath = (data.get("filepath") or "").strip()
    _authorize_filepath(filepath, tenant_context, registry, kind="image")
    drive_override = await _resolve_drive_override(filepath, tenant_context, config, tenancy_store)
    return await _in_gate(config, media_service.get_original_image, filepath, drive_override, heavy=True)


async def get_full_image(
    media_service: MediaService, data: dict, *, tenant_context: Optional[TenantContext],
    registry: DatasetRegistry, config: Settings, tenancy_store: Optional[TenancyStore],
) -> dict:
    filepath = (data.get("filepath") or "").strip()
    _authorize_filepath(filepath, tenant_context, registry, kind="image")
    drive_override = await _resolve_drive_override(filepath, tenant_context, config, tenancy_store)
    return await _in_gate(config, media_service.get_full_image, filepath, drive_override, heavy=True)


async def get_document(
    media_service: MediaService, data: dict, *, tenant_context: Optional[TenantContext],
    registry: DatasetRegistry, config: Settings, tenancy_store: Optional[TenancyStore],
) -> dict:
    filepath = (data.get("filepath") or "").strip()
    # See MediaService.get_document's docstring: only used for a
    # Drive-backed record, which has no local Path to pull an extension
    # from otherwise. The frontend already has this — see DocHit.filename.
    filename_hint = (data.get("filename") or "").strip()
    _authorize_filepath(filepath, tenant_context, registry, kind="document")
    drive_override = await _resolve_drive_override(filepath, tenant_context, config, tenancy_store)
    return await run_in_threadpool(media_service.get_document, filepath, filename_hint, drive_override)


async def resolve_raw_document(
    media_service: MediaService, filepath: str, filename_hint: str = "", *,
    tenant_context: Optional[TenantContext], registry: DatasetRegistry,
    config: Settings, tenancy_store: Optional[TenancyStore],
) -> "tuple[LocalDocSource | DriveDocSource, Optional[DriveStorage]]":
    """Returns the resolved source alongside the drive_override (if any)
    so routes/media_routes.py's /doc/raw can reuse the same tenant-scoped
    DriveStorage for the follow-up download_doc_range call below instead
    of re-resolving it (a second DB round-trip) or re-authorizing."""
    _authorize_filepath(filepath, tenant_context, registry, kind="document")
    drive_override = await _resolve_drive_override(filepath, tenant_context, config, tenancy_store)
    source = await run_in_threadpool(media_service.resolve_raw_document, filepath, filename_hint)
    return source, drive_override


async def download_doc_range(
    media_service: MediaService, file_id: str, range_header: Optional[str],
    drive_override: Optional[DriveStorage] = None,
) -> DriveRangeResult:
    return await run_in_threadpool(media_service.download_doc_range, file_id, range_header, drive_override)
