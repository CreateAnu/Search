from __future__ import annotations

from typing import Optional

from fastapi import APIRouter, Depends, Request

from controllers import search_controller
from dependencies import get_sessions, require_tenant_context
from routes._request_json import json_body
from services.dataset_session import DatasetSessionManager
from services.tenancy.tenancy_service import TenantContext
from utils.exceptions import ValidationError

router = APIRouter()


@router.post("/search/text")
async def search_text(
    request: Request,
    sessions: DatasetSessionManager = Depends(get_sessions),
    tenant_context: Optional[TenantContext] = Depends(require_tenant_context),
):
    data = await json_body(request)
    return await search_controller.search_text(sessions, data, tenant_context=tenant_context)


@router.post("/search/image")
async def search_image(
    request: Request,
    sessions: DatasetSessionManager = Depends(get_sessions),
    tenant_context: Optional[TenantContext] = Depends(require_tenant_context),
):
    form = await request.form()
    upload = form.get("file")
    if upload is None:
        raise ValidationError("no file uploaded")
    image_bytes = await upload.read()
    # Every other form field (n, threshold, folder_filter, dataset_id(s))
    # comes through as a plain string, same shape Flask's request.form gave.
    form_fields = {k: v for k, v in form.multi_items() if k != "file"}
    return await search_controller.search_image(sessions, image_bytes, form_fields, tenant_context=tenant_context)


@router.post("/search/doc")
async def search_doc(
    request: Request,
    sessions: DatasetSessionManager = Depends(get_sessions),
    tenant_context: Optional[TenantContext] = Depends(require_tenant_context),
):
    data = await json_body(request)
    return await search_controller.search_doc(sessions, data, tenant_context=tenant_context)
