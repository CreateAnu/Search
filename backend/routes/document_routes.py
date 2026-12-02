from __future__ import annotations

from typing import Optional

from fastapi import APIRouter, Depends, Request

from controllers import document_controller
from dependencies import get_sessions, require_tenant_context
from services.dataset_session import DatasetSessionManager
from services.tenancy.tenancy_service import TenantContext

router = APIRouter()


@router.get("/documents")
async def list_doc_folders(
    request: Request,
    sessions: DatasetSessionManager = Depends(get_sessions),
    tenant_context: Optional[TenantContext] = Depends(require_tenant_context),
):
    return await document_controller.list_doc_folders(sessions, dict(request.query_params), tenant_context=tenant_context)


@router.get("/documents/list")
async def list_documents(
    request: Request,
    sessions: DatasetSessionManager = Depends(get_sessions),
    tenant_context: Optional[TenantContext] = Depends(require_tenant_context),
):
    return await document_controller.list_documents(sessions, dict(request.query_params), tenant_context=tenant_context)
