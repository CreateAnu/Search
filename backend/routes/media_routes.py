from __future__ import annotations

from typing import Optional

from fastapi import APIRouter, Depends, Request
from fastapi.responses import FileResponse, Response

from config import Settings
from controllers import media_controller
from dependencies import (
    get_config,
    get_dataset_registry,
    get_media_service,
    get_tenancy_store,
    get_tenant_or_guest_context,
    mint_media_ticket,
    require_tenant_context,
    require_tenant_context_or_ticket,
)
from routes._request_json import json_body
from services.dataset_registry import DatasetRegistry
from services.media_service import DriveDocSource, LocalDocSource, MediaService
from services.tenancy.tenancy_service import TenantContext
from services.tenancy.tenancy_store import TenancyStore

router = APIRouter()


@router.post("/doc/raw-ticket")
async def doc_raw_ticket(config: Settings = Depends(get_config), tenant_context: TenantContext = Depends(get_tenant_or_guest_context)):
    """See dependencies.mint_media_ticket's docstring for why this exists
    at all: GET /doc/raw is loaded via a raw URL (download link, iframe
    src, pdf.js's own fetch) that can never carry an Authorization
    header. This route is a real fetch() from the frontend (Authorization
    header goes through fine) that trades the caller's actual sign-in
    session for a short-lived ticket scoped to that alone — call this
    once per document-viewer open, then pass the result as /doc/raw's
    `ticket` query param (see api-client.js's getDocRawTicket/getDocRawUrl).

    Depends on get_tenant_or_guest_context (not get_tenant_context /
    require_tenant_context / require_tenant_context_or_ticket): minting a
    ticket only ever makes sense for an actually signed-in tenant OR a
    guest (GUEST_DEMO_MODE_PLAN.md §3.5 — this used to be the one read
    still gated on the strict, guest-blind get_tenant_context, so a guest
    could see thumbnails/full images but not open a PDF), so this 503s if
    sign-in isn't configured on this deployment at all and 401s for a
    missing/invalid bearer token — there's no "ticket for an anonymous
    caller" case the way require_tenant_context's None-passthrough allows
    elsewhere. A deployment that never configured sign-in never needed
    this route in the first place: /doc/raw already lets it through
    unauthenticated. is_guest is passed straight through to
    mint_media_ticket so the ticket itself carries that distinction
    (a guest's user.id, "guest", isn't a real resolvable tenant row) —
    see that function's docstring.
    """
    return {"ticket": mint_media_ticket(config, tenant_context.user.id, is_guest=tenant_context.is_guest)}


@router.get("/thumb/{token}")
async def thumb(
    token: str,
    response: Response,
    media_service: MediaService = Depends(get_media_service),
    registry: DatasetRegistry = Depends(get_dataset_registry),
    config: Settings = Depends(get_config),
    tenancy_store: Optional[TenancyStore] = Depends(get_tenancy_store),
    # require_tenant_context (not get_optional_tenant_context): once
    # sign-in is configured on this deployment, viewing actual image
    # bytes needs a valid session, not just an optional one — see
    # controllers/media_controller.py's _authorize_filepath.
    tenant_context: Optional[TenantContext] = Depends(require_tenant_context),
):
    # GET + path-segment token, not POST + JSON body — restored REST
    # semantics (see CHANGES.md / smart-py3-fix-plan.md #6). `token` is
    # a URL-safe base64 encoding of the real filepath (see
    # media_controller.decode_media_ref's docstring for why a raw
    # filepath, especially a Windows one, can't ride in a path segment
    # as-is); wrapped in a dict here purely so get_thumbnail below keeps
    # the same {"filepath": ...} shape /doc/view still POSTs.
    filepath = media_controller.decode_media_ref(token)
    # The browser may reuse a thumbnail it already has instead of asking again
    # (every search re-requested the same photos). `private`: never shared caches.
    response.headers["Cache-Control"] = "private, max-age=3600"
    return await media_controller.get_thumbnail(
        media_service, {"filepath": filepath}, tenant_context=tenant_context, registry=registry,
        config=config, tenancy_store=tenancy_store,
    )


@router.get("/full/{token}")
async def full_image(
    token: str,
    media_service: MediaService = Depends(get_media_service),
    registry: DatasetRegistry = Depends(get_dataset_registry),
    config: Settings = Depends(get_config),
    tenancy_store: Optional[TenancyStore] = Depends(get_tenancy_store),
    tenant_context: Optional[TenantContext] = Depends(require_tenant_context),
):
    filepath = media_controller.decode_media_ref(token)
    return await media_controller.get_full_image(
        media_service, {"filepath": filepath}, tenant_context=tenant_context, registry=registry,
        config=config, tenancy_store=tenancy_store,
    )


@router.get("/original/{token}")
async def original_image(
    token: str,
    media_service: MediaService = Depends(get_media_service),
    registry: DatasetRegistry = Depends(get_dataset_registry),
    config: Settings = Depends(get_config),
    tenancy_store: Optional[TenancyStore] = Depends(get_tenancy_store),
    tenant_context: Optional[TenantContext] = Depends(require_tenant_context),
):
    """Full-quality copy for the viewer's zoom — same auth and token format as
    /full, see MediaService.get_original_image."""
    filepath = media_controller.decode_media_ref(token)
    return await media_controller.get_original_image(
        media_service, {"filepath": filepath}, tenant_context=tenant_context, registry=registry,
        config=config, tenancy_store=tenancy_store,
    )


@router.post("/doc/view")
async def doc_view(
    request: Request,
    media_service: MediaService = Depends(get_media_service),
    registry: DatasetRegistry = Depends(get_dataset_registry),
    config: Settings = Depends(get_config),
    tenancy_store: Optional[TenancyStore] = Depends(get_tenancy_store),
    tenant_context: Optional[TenantContext] = Depends(require_tenant_context),
):
    data = await json_body(request)
    return await media_controller.get_document(
        media_service, data, tenant_context=tenant_context, registry=registry,
        config=config, tenancy_store=tenancy_store,
    )


@router.get("/doc/raw")
async def doc_raw(
    request: Request,
    media_service: MediaService = Depends(get_media_service),
    registry: DatasetRegistry = Depends(get_dataset_registry),
    config: Settings = Depends(get_config),
    tenancy_store: Optional[TenancyStore] = Depends(get_tenancy_store),
    # require_tenant_context_or_ticket, not require_tenant_context: this
    # route is only ever reached via a raw URL (download link, iframe
    # src, pdf.js's own fetch) that can't carry the Authorization header
    # every other tenant-scoped route uses — see doc_raw_ticket above and
    # dependencies.require_tenant_context_or_ticket's docstring.
    tenant_context: Optional[TenantContext] = Depends(require_tenant_context_or_ticket),
):
    filepath = (request.query_params.get("filepath") or "").strip()
    # See MediaService.resolve_raw_document's docstring: only meaningful
    # for a Drive-backed record, which has no local Path to read a
    # filename/extension from otherwise.
    filename_hint = (request.query_params.get("filename") or "").strip()
    download = request.query_params.get("download", "0") == "1"

    source, drive_override = await media_controller.resolve_raw_document(
        media_service, filepath, filename_hint, tenant_context=tenant_context,
        registry=registry, config=config, tenancy_store=tenancy_store,
    )

    if isinstance(source, LocalDocSource):
        # Unchanged from before Drive-backed docs existed: FileResponse
        # (Starlette) natively handles conditional / HTTP Range requests,
        # same as Flask's send_file(..., conditional=True) did — needed
        # for PDF.js's page-by-page streaming via /doc/raw.
        return FileResponse(
            path=source.path,
            media_type=source.mime_type,
            filename=source.path.name if download else None,
            content_disposition_type="attachment" if download else "inline",
        )

    # DriveDocSource: no local file for FileResponse to stream, so this
    # forwards the browser's own Range header straight through to Drive
    # (see DriveStorage.download_bytes_range) and mirrors back whatever
    # Drive answered — 206 + Content-Range for a partial request PDF.js
    # made while paging through a large PDF, or a plain 200 for a first
    # load / a TXT-MD <iframe> / a full download. This is the manual
    # equivalent of what FileResponse does automatically for a local file
    # above; there's no framework-level "FileResponse, but from Drive".
    assert isinstance(source, DriveDocSource)
    range_header = request.headers.get("range")
    result = await media_controller.download_doc_range(media_service, source.file_id, range_header, drive_override)

    headers = {"Accept-Ranges": "bytes", "Content-Length": str(len(result.content))}
    if download:
        # A minimal Content-Disposition — unlike FileResponse's own
        # RFC 6266 handling (which also emits a filename*=UTF-8'' fallback
        # for non-ASCII names), this just quotes the name and escapes a
        # literal `"` so a stray quote in an uploaded filename can't break
        # the header. Good enough for the common case; a non-ASCII
        # filename here just renders as-is in most modern browsers rather
        # than going through the RFC's fallback encoding.
        safe_filename = source.filename.replace('"', "'")
        headers["Content-Disposition"] = f'attachment; filename="{safe_filename}"'
    if result.status_code == 206 and result.content_range:
        headers["Content-Range"] = result.content_range

    return Response(
        content=result.content,
        status_code=result.status_code,
        media_type=source.mime_type,
        headers=headers,
    )
