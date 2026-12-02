from __future__ import annotations

from typing import Optional, Tuple

from fastapi import APIRouter, Depends, Request

from controllers import status_controller
from dependencies import get_device_info, get_optional_tenant_context, get_sessions
from services.dataset_session import DatasetSessionManager
from services.tenancy.tenancy_service import TenantContext

router = APIRouter()


@router.get("/status")
async def status(
    request: Request,
    sessions: DatasetSessionManager = Depends(get_sessions),
    device_info: Tuple[str, str] = Depends(get_device_info),
    # Soft-optional, same as routes/dataset_routes.py's /datasets — this
    # is called unconditionally on every page load (signed in or not),
    # so it can't 401 a signed-out visitor the way require_tenant_context
    # would. Scopes to the tenant's own dataset when a valid bearer
    # token IS presented; unchanged (whole-server pooled count) when not.
    tenant_context: Optional[TenantContext] = Depends(get_optional_tenant_context),
):
    device, model_name = device_info
    return await status_controller.get_status(
        sessions, dict(request.query_params), device, model_name, tenant_context=tenant_context,
    )


@router.get("/folders")
async def list_folders(
    request: Request,
    sessions: DatasetSessionManager = Depends(get_sessions),
    tenant_context: Optional[TenantContext] = Depends(get_optional_tenant_context),
):
    return await status_controller.list_folders(sessions, dict(request.query_params), tenant_context=tenant_context)


@router.delete("/cleanup/stale")
async def cleanup_stale(request: Request, sessions: DatasetSessionManager = Depends(get_sessions)):
    return await status_controller.cleanup_stale(sessions, dict(request.query_params))
