from __future__ import annotations

from typing import Optional

from fastapi import APIRouter, Depends, Request

from controllers import dataset_controller
from dependencies import get_optional_tenant_context, get_sessions
from routes._request_json import json_body
from routes.admin_routes import require_role
from services.dataset_session import DatasetSessionManager
from services.tenancy.tenancy_service import TenantContext

router = APIRouter()


@router.get("/datasets")
async def list_datasets(
    sessions: DatasetSessionManager = Depends(get_sessions),
    tenant_context: Optional[TenantContext] = Depends(get_optional_tenant_context),
):
    return await dataset_controller.list_datasets(sessions, tenant_context=tenant_context)


@router.post("/datasets/active")
async def set_active_dataset(
    request: Request,
    sessions: DatasetSessionManager = Depends(get_sessions),
    tenant_context: Optional[TenantContext] = Depends(get_optional_tenant_context),
):
    data = await json_body(request)
    return await dataset_controller.set_active_dataset(sessions, data, tenant_context=tenant_context)


@router.post("/datasets/merge")
async def merge_datasets(
    request: Request,
    sessions: DatasetSessionManager = Depends(get_sessions),
    # Admin-only: had no auth dependency at all before this fix (see
    # controllers/dataset_controller.py's merge_datasets docstring for why
    # this is gated by role rather than tenant_context like the other two
    # routes in this file).
    _admin_username: str = Depends(require_role("admin")),
):
    data = await json_body(request)
    return await dataset_controller.merge_datasets(sessions, data)
