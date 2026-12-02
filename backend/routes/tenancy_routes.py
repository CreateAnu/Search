"""Multi-tenancy routes — /tenancy/*. See V2_MULTI_TENANCY_PLAN.md Step 4.

Thin per this codebase's routes/controllers split — see
controllers/tenancy_controller.py for the actual logic. Authenticated
the same Authorization: Bearer way as /admin/* and /auth/google/*, via
dependencies.get_tenant_context (built on Step 3's sign-in session, not
require_drive_user or admin auth — a Drive session and an admin token
should never be able to reach these).
"""
from __future__ import annotations

from fastapi import APIRouter, Depends, Request

from controllers import tenancy_controller
from dependencies import get_tenancy_store, get_tenant_context
from routes._request_json import json_body
from services.tenancy.tenancy_service import TenantContext
from services.tenancy.tenancy_store import TenancyStore

router = APIRouter(prefix="/tenancy", tags=["tenancy"])


@router.get("/me")
async def get_my_tenant(context: TenantContext = Depends(get_tenant_context)):
    """The caller's own tenant + dataset — see
    controllers/tenancy_controller.get_my_tenant. `context` is resolved
    server-side from the bearer token; a request can never name another
    tenant here."""
    return tenancy_controller.get_my_tenant(context)


@router.post("/members")
async def add_member(
    request: Request,
    context: TenantContext = Depends(get_tenant_context),
    store: TenancyStore = Depends(get_tenancy_store),
):
    """Invite a second user into the caller's own tenant (by email) —
    see controllers/tenancy_controller.add_member for the current
    no-role-check caveat."""
    data = await json_body(request)
    return await tenancy_controller.add_member(store, context, data)
