"""Per-tenant equivalents of admin_routes.py's upload/drive-sync/reclassify
— same underlying logic (admin_controller.upload_images/upload_documents/
sync_with_drive/reclassify_photo_to_document/reclassify_document_to_photo),
reused as-is, just authenticated and scoped differently: a signed-in
tenant (dependencies.get_tenant_context) instead of the shared operator
admin login, and gated on *that tenant's own* connected Drive
(dependencies.get_user_drive_storage) instead of the operator's single
global one (dependencies.get_drive_storage), and never a client-supplied
dataset_id — every call is forced to context.tenant.default_dataset_id,
same reasoning as controllers/drive_import_controller.py's module
docstring on why that's the only safe way to keep one tenant's upload
from landing in another tenant's dataset.

The two reclassify routes below now actually use `drive_storage`'s
return value (a Drive-backed photo needs this tenant's own connected
Drive to read its bytes back — the dataset's own DocumentPhotoRouter has
a *different*, server-global DriveStorage of its own, with no access to
this tenant's Drive files; see DocumentPhotoRouter.load_photo_bytes's
own docstring on `drive_override`), on top of still being the "signed
in AND has Drive connected" gate every other action in this file also
gets from this same dependency — see each route's own comment. Both of
these were missing until this router's own follow-up fix
(DRIVE_LABELS_SELECTION_PLAN.md Issue 6): the routes originally only
ever existed under admin_routes.py, gated by require_role("admin") —
reachable by the single shared operator account only, never by an
ordinary signed-in tenant, and once given the tenant-scoped counterpart
the others already have, that counterpart resolved this tenant's own
Drive connection but discarded it, silently falling back to the
operator's own (typically unconfigured in a multi-tenant deployment)
server-global Drive. The original admin-only routes are left in place
unchanged (the operator's single-tenant archival-tool flow still needs
them, and correctly keeps using DocumentPhotoRouter's own server-global
DriveStorage — see controllers/admin_controller.py's
reclassify_photo_to_document/reclassify_document_to_photo, whose
`drive_storage` param defaults to None for exactly that caller).

This exists because admin.html's own upload/sync section (which this
mirrors) only ever worked for the single shared operator account — see
that page's own header comment — and doesn't (can't) work for an
individual signed-in tenant at all. See frontend/providers/storage-
provider.js and frontend/storage.html for the page this backs, and
frontend/admin.html's own header comment for why that page is left as a
local/manual-testing tool rather than pointed at these routes instead.

Guest / demo mode (GUEST_DEMO_MODE_PLAN.md §3.3): this is the one router
where a guest needs to reach a read (list_labels/get_label) that sits
right next to writes (apply_label/delete_label) under what used to be a
single uniform get_tenant_context gate — those four now split onto
get_tenant_or_guest_context / require_non_guest respectively, see the
labels section below. Every other route in this file (upload, drive-
sync, reclassify, bulk-delete) still depends on unchanged
get_tenant_context via get_user_drive_storage and needs no change at
all: a guest's synthetic tenant never has a Drive connection row, and
get_user_drive_storage requires a real tenant_user-role token before it
even gets that far — see dependencies.get_tenant_context's own
docstring and dependencies.require_non_guest_optional's docstring for
why that's a real guard, not an oversight.
"""
from __future__ import annotations

from typing import List, Optional

from fastapi import APIRouter, Depends, File, Form, Request
from fastapi import UploadFile
from fastapi.responses import JSONResponse

from config import Settings
from controllers import admin_controller, label_controller
from dependencies import (
    get_config,
    get_labels_store,
    get_sessions,
    get_tenant_context,
    get_tenant_or_guest_context,
    get_user_drive_storage,
    require_non_guest,
)
from routes._request_json import json_body
from services.dataset_session import DatasetSessionManager
from services.drive_storage import DriveStorage
from services.labels_store import LabelsStore
from services.photo_rotation import rotate_photos
from services.tenancy.tenancy_service import TenantContext
from utils.exceptions import NotFoundError, ValidationError

router = APIRouter(prefix="/tenant-storage", tags=["tenant-storage"])

_NO_STORE_HEADERS = {"Cache-Control": "no-store"}


@router.post("/upload/images")
async def upload_images(
    folder_name: str = Form(default=""),
    files: List[UploadFile] = File(...),
    sessions: DatasetSessionManager = Depends(get_sessions),
    config: Settings = Depends(get_config),
    # Unlike admin_routes.py's admin_upload_images, this is never
    # Optional — get_user_drive_storage itself already 404s a tenant with
    # no Drive connection (see dependencies.py), so
    # admin_controller.upload_images' own drive_storage-is-None fail
    # path below is defense in depth, not the primary guard here.
    drive_storage: DriveStorage = Depends(get_user_drive_storage),
    context: TenantContext = Depends(get_tenant_context),
):
    try:
        result = await admin_controller.upload_images(
            config, sessions, context.tenant.default_dataset_id, folder_name, files, drive_storage=drive_storage,
        )
    except ValidationError as exc:
        return JSONResponse({"error": str(exc)}, status_code=400, headers=_NO_STORE_HEADERS)
    return JSONResponse(result, headers=_NO_STORE_HEADERS)


@router.post("/upload/documents")
async def upload_documents(
    folder_name: str = Form(default=""),
    files: List[UploadFile] = File(...),
    sessions: DatasetSessionManager = Depends(get_sessions),
    config: Settings = Depends(get_config),
    drive_storage: DriveStorage = Depends(get_user_drive_storage),
    context: TenantContext = Depends(get_tenant_context),
):
    try:
        result = await admin_controller.upload_documents(
            config, sessions, context.tenant.default_dataset_id, folder_name, files, drive_storage=drive_storage,
        )
    except ValidationError as exc:
        return JSONResponse({"error": str(exc)}, status_code=400, headers=_NO_STORE_HEADERS)
    return JSONResponse(result, headers=_NO_STORE_HEADERS)


@router.post("/drive-sync")
async def drive_sync(
    request: Request,
    sessions: DatasetSessionManager = Depends(get_sessions),
    drive_storage: DriveStorage = Depends(get_user_drive_storage),
    context: TenantContext = Depends(get_tenant_context),
):
    """Reconciles this tenant's own already-indexed photos against their
    own connected Drive's current state — see
    IndexingService.sync_with_drive for what that actually removes and
    why. folder_name optional (body: {"folder_name": "..."}) — omitted
    means every folder in this tenant's dataset, same as
    admin_controller.sync_with_drive's existing default."""
    data = await json_body(request)
    try:
        result = await admin_controller.sync_with_drive(
            sessions, context.tenant.default_dataset_id, data.get("folder_name", ""), drive_storage=drive_storage,
        )
    except ValidationError as exc:
        return JSONResponse({"error": str(exc)}, status_code=400, headers=_NO_STORE_HEADERS)
    return JSONResponse(result, headers=_NO_STORE_HEADERS)


@router.post("/images/reclassify")
async def reclassify_photo_to_document(
    request: Request,
    sessions: DatasetSessionManager = Depends(get_sessions),
    # This tenant's own connected Drive — actually used now (for a
    # Drive-backed photo's bytes), not just a "signed in AND Drive
    # connected" gate. The dataset's own DocumentPhotoRouter has a
    # *different* DriveStorage of its own (the single, server-global
    # GOOGLE_OAUTH_TOKEN_FILE one — see services/dataset_session.py),
    # which has no access to this tenant's own Drive files, so it can't
    # be relied on here; see DocumentPhotoRouter.load_photo_bytes's own
    # docstring on `drive_override` for the full reasoning (same
    # override pattern controllers/media_controller.py's
    # _resolve_drive_override already uses everywhere else a signed-in
    # tenant's Drive-backed file gets read).
    drive_storage: DriveStorage = Depends(get_user_drive_storage),
    context: TenantContext = Depends(get_tenant_context),
):
    """Per-tenant equivalent of admin_routes.py's POST /admin/images/reclassify
    — same admin_controller.reclassify_photo_to_document, reused as-is,
    just forced to this tenant's own dataset (never a client-supplied
    dataset_id, same reasoning as upload_images/upload_documents/
    drive_sync above). Body: {"file_id": str}."""
    data = await json_body(request)
    try:
        result = await admin_controller.reclassify_photo_to_document(
            sessions, context.tenant.default_dataset_id, data.get("file_id", ""),
            drive_storage=drive_storage,
        )
    except ValidationError as exc:
        return JSONResponse({"error": str(exc)}, status_code=400, headers=_NO_STORE_HEADERS)
    return JSONResponse(result, headers=_NO_STORE_HEADERS)


@router.post("/documents/reclassify")
async def reclassify_document_to_photo(
    request: Request,
    sessions: DatasetSessionManager = Depends(get_sessions),
    # Same reasoning as reclassify_photo_to_document above — this
    # tenant's own connected Drive is actually used now, not just a gate.
    drive_storage: DriveStorage = Depends(get_user_drive_storage),
    context: TenantContext = Depends(get_tenant_context),
):
    """Per-tenant equivalent of admin_routes.py's POST /admin/documents/reclassify
    — the reverse of reclassify_photo_to_document above. Only works on a
    document whose source_type == "photo" (see
    admin_controller.reclassify_document_to_photo). Body: {"file_id": str}."""
    data = await json_body(request)
    try:
        result = await admin_controller.reclassify_document_to_photo(
            sessions, context.tenant.default_dataset_id, data.get("file_id", ""),
            drive_storage=drive_storage,
        )
    except ValidationError as exc:
        return JSONResponse({"error": str(exc)}, status_code=400, headers=_NO_STORE_HEADERS)
    return JSONResponse(result, headers=_NO_STORE_HEADERS)


# ── bulk delete (DRIVE_LABELS_SELECTION_PLAN.md Issue 4) ───────────────────
# Index-only — see admin_controller.bulk_delete_photos/bulk_delete_documents'
# own docstrings for why. Gated on get_user_drive_storage the same
# "signed in AND Drive connected" way every other route above is — these
# two don't need the DriveStorage return value either (same as the
# reclassify pair), it's purely the gate.
@router.post("/images/rotate")
async def rotate_images(
    request: Request,
    sessions: DatasetSessionManager = Depends(get_sessions),
    context: TenantContext = Depends(get_tenant_context),
):
    """Turn the selected photos. Body: {"ids": [photo id, ...], "degrees":
    90 | -90 | 180}. The turn is saved with each photo (its original file is
    never changed) and comes back on every hit as `rotation`. Signed-in only
    like every route here; needs no Drive connection. Returns
    {"rotations": {id: 0|90|180|270}}."""
    data = await json_body(request)
    bundle = await sessions.get_or_build(context.tenant.default_dataset_id)
    try:
        rotations = await rotate_photos(bundle.image_store, data.get("ids") or [], data.get("degrees"))
    except ValidationError as exc:
        return JSONResponse({"error": str(exc)}, status_code=400, headers=_NO_STORE_HEADERS)
    except NotFoundError as exc:
        return JSONResponse({"error": str(exc)}, status_code=404, headers=_NO_STORE_HEADERS)
    return JSONResponse({"rotations": rotations}, headers=_NO_STORE_HEADERS)


@router.post("/images/delete")
async def bulk_delete_images(
    request: Request,
    sessions: DatasetSessionManager = Depends(get_sessions),
    drive_storage: DriveStorage = Depends(get_user_drive_storage),
    context: TenantContext = Depends(get_tenant_context),
):
    """Bulk version of the selection tray's Delete action. Body:
    {"file_ids": [str, ...]}. Never all-or-nothing — a bad id in the
    batch is reported in `failed`, everything else still gets removed;
    see admin_controller.bulk_delete_photos."""
    data = await json_body(request)
    try:
        result = await admin_controller.bulk_delete_photos(
            sessions, context.tenant.default_dataset_id, data.get("file_ids") or [],
        )
    except ValidationError as exc:
        return JSONResponse({"error": str(exc)}, status_code=400, headers=_NO_STORE_HEADERS)
    return JSONResponse(result, headers=_NO_STORE_HEADERS)


@router.post("/documents/delete")
async def bulk_delete_documents(
    request: Request,
    sessions: DatasetSessionManager = Depends(get_sessions),
    drive_storage: DriveStorage = Depends(get_user_drive_storage),
    context: TenantContext = Depends(get_tenant_context),
):
    """Document counterpart to bulk_delete_images above — see
    admin_controller.bulk_delete_documents for why this removes every
    chunk of each named document, not just its first one."""
    data = await json_body(request)
    try:
        result = await admin_controller.bulk_delete_documents(
            sessions, context.tenant.default_dataset_id, data.get("file_ids") or [],
        )
    except ValidationError as exc:
        return JSONResponse({"error": str(exc)}, status_code=400, headers=_NO_STORE_HEADERS)
    return JSONResponse(result, headers=_NO_STORE_HEADERS)


# ── labels (DRIVE_LABELS_SELECTION_PLAN.md Issue 3) ─────────────────────────
# Sign-in only, not Drive-connected — see services/labels_store.py's own
# module docstring for that decision. No get_user_drive_storage
# dependency here, unlike every route above.
#
# Guest mode (GUEST_DEMO_MODE_PLAN.md §3.3): list_labels/get_label are
# reads — a guest browsing the demo should see labels exactly like any
# signed-in tenant would, so both take get_tenant_or_guest_context.
# apply_label/delete_label are writes, so both take require_non_guest
# instead, which wraps that same dependency and 403s a guest
# specifically rather than silently 401ing (a guest DOES have a valid
# token here — they're just not allowed this particular action).
@router.get("/labels")
async def list_labels(
    store: Optional[LabelsStore] = Depends(get_labels_store),
    context: TenantContext = Depends(get_tenant_or_guest_context),
):
    """[{name, count}] for every label this tenant has created — powers
    features/labels/labels.js's top-level browse list."""
    try:
        result = await label_controller.list_labels(store, context.tenant.id)
    except ValidationError as exc:
        return JSONResponse({"error": str(exc)}, status_code=400, headers=_NO_STORE_HEADERS)
    return JSONResponse(result, headers=_NO_STORE_HEADERS)


@router.post("/labels")
async def apply_label(
    request: Request,
    store: Optional[LabelsStore] = Depends(get_labels_store),
    context: TenantContext = Depends(require_non_guest),
):
    """Creates `name` if it doesn't already exist for this tenant and
    adds every item in `items` to it (upsert — an already-labeled item
    just has its metadata refreshed). Body: {"name": str, "items":
    [{"id": str, "dataset_id": str, ...}, ...]} — see selection.js's
    applyTag for the exact item shape this expects."""
    data = await json_body(request)
    try:
        result = await label_controller.apply_label(
            store, context.tenant.id, data.get("name", ""), data.get("items") or [],
        )
    except ValidationError as exc:
        return JSONResponse({"error": str(exc)}, status_code=400, headers=_NO_STORE_HEADERS)
    return JSONResponse(result, headers=_NO_STORE_HEADERS)


@router.get("/labels/{name}")
async def get_label(
    name: str,
    store: Optional[LabelsStore] = Depends(get_labels_store),
    context: TenantContext = Depends(get_tenant_or_guest_context),
):
    """{"name": str, "items": [...]} — every item this label carries,
    mixing both photos and documents (see DRIVE_LABELS_SELECTION_PLAN.md
    Issue 2). 404s (via the app's global NotFoundError handler) when
    this tenant has no label by this name."""
    try:
        result = await label_controller.get_label(store, context.tenant.id, name)
    except ValidationError as exc:
        return JSONResponse({"error": str(exc)}, status_code=400, headers=_NO_STORE_HEADERS)
    return JSONResponse(result, headers=_NO_STORE_HEADERS)


@router.delete("/labels/{name}")
async def delete_label(
    name: str,
    store: Optional[LabelsStore] = Depends(get_labels_store),
    context: TenantContext = Depends(require_non_guest),
):
    """Removes the label and every item on it (its members' underlying
    photos/documents are untouched — only the label itself is deleted).
    404s the same way get_label above does for an unknown name."""
    try:
        result = await label_controller.delete_label(store, context.tenant.id, name)
    except ValidationError as exc:
        return JSONResponse({"error": str(exc)}, status_code=400, headers=_NO_STORE_HEADERS)
    return JSONResponse(result, headers=_NO_STORE_HEADERS)