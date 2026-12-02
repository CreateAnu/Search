from __future__ import annotations

from typing import Optional

from fastapi import APIRouter, Depends, Request

from controllers import album_controller
from dependencies import get_sessions, require_tenant_context
from services.dataset_session import DatasetSessionManager
from services.tenancy.tenancy_service import TenantContext

router = APIRouter()


@router.get("/albums")
async def list_albums(
    request: Request,
    sessions: DatasetSessionManager = Depends(get_sessions),
    tenant_context: Optional[TenantContext] = Depends(require_tenant_context),
):
    return await album_controller.list_albums(sessions, dict(request.query_params), tenant_context=tenant_context)


@router.get("/albums/photos")
async def get_album_photos(
    request: Request,
    sessions: DatasetSessionManager = Depends(get_sessions),
    tenant_context: Optional[TenantContext] = Depends(require_tenant_context),
):
    return await album_controller.get_album_photos(sessions, dict(request.query_params), tenant_context=tenant_context)
