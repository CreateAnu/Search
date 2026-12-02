"""Tenancy controllers — thin, per this codebase's routes/controllers
split (see routes/tenancy_routes.py). Created once Step 4 had more than
a one-liner's worth of logic to put somewhere, per that route module's
own docstring note.
"""
from __future__ import annotations

from services.tenancy.tenancy_service import TenantContext
from services.tenancy.tenancy_store import TenancyStore
from utils.exceptions import ValidationError


def get_my_tenant(context: TenantContext) -> dict:
    """GET /tenancy/me — the caller's own tenant + dataset. Nothing here
    ever takes a tenant/dataset id from the request; `context` is
    resolved server-side from the caller's session token (see
    dependencies.get_tenant_context) precisely so a request can't name
    someone else's tenant."""
    return {
        "user": {"id": context.user.id, "email": context.user.email},
        "tenant": {
            "id": context.tenant.id,
            "name": context.tenant.name,
            "default_dataset_id": context.tenant.default_dataset_id,
        },
    }


async def add_member(store: TenancyStore, context: TenantContext, data: dict) -> dict:
    """POST /tenancy/members — invite a second user into the caller's
    own tenant. The caller only ever adds members to *their own*
    resolved tenant (context.tenant.id) — never a tenant_id taken from
    the request body, same isolation reasoning as get_my_tenant above.
    No role check beyond "is a member of this tenant at all" yet (see
    V2_MULTI_TENANCY_PLAN.md's "Not part of this foundation" — tenant
    roles/permissions beyond "owner" are explicitly future work); today
    every existing member can invite another.
    """
    email = (data.get("email") or "").strip()
    if not email:
        raise ValidationError("email is required")
    role = (data.get("role") or "member").strip() or "member"

    new_user = await store.get_or_create_user(email)
    membership = await store.add_member(context.tenant.id, new_user.id, role)
    return {
        "tenant_id": membership.tenant_id,
        "user": {"id": new_user.id, "email": new_user.email},
        "role": membership.role,
    }
