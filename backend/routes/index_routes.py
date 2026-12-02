from __future__ import annotations

from typing import Optional

from fastapi import APIRouter, Depends, Request

from controllers import index_controller
from dependencies import get_sessions, require_non_guest_optional
from routes._request_json import json_body
from services.dataset_session import DatasetSessionManager
from services.tenancy.tenancy_service import TenantContext

router = APIRouter()


@router.post("/index")
async def index_folder_route(
    request: Request,
    sessions: DatasetSessionManager = Depends(get_sessions),
    tenant_context: Optional[TenantContext] = Depends(require_non_guest_optional),
):
    data = await json_body(request)
    return await index_controller.index_folder(sessions, data, tenant_context=tenant_context)


@router.post("/index/all")
async def index_all(
    request: Request,
    sessions: DatasetSessionManager = Depends(get_sessions),
    tenant_context: Optional[TenantContext] = Depends(require_non_guest_optional),
):
    data = await json_body(request)
    return await index_controller.index_all(sessions, data, tenant_context=tenant_context)


@router.post("/index/doc")
async def index_doc_folder_route(
    request: Request,
    sessions: DatasetSessionManager = Depends(get_sessions),
    tenant_context: Optional[TenantContext] = Depends(require_non_guest_optional),
):
    data = await json_body(request)
    return await index_controller.index_doc_folder(sessions, data, tenant_context=tenant_context)


@router.post("/index/doc/all")
async def index_doc_all(
    request: Request,
    sessions: DatasetSessionManager = Depends(get_sessions),
    tenant_context: Optional[TenantContext] = Depends(require_non_guest_optional),
):
    data = await json_body(request)
    return await index_controller.index_doc_all(sessions, data, tenant_context=tenant_context)
