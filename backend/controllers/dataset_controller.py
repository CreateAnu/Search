from __future__ import annotations

from typing import Optional

from services.dataset_session import DatasetSessionManager
from services.tenancy.tenancy_service import TenantContext
from utils.exceptions import ValidationError


async def list_datasets(
    sessions: DatasetSessionManager, *, tenant_context: Optional[TenantContext] = None,
) -> dict:
    """Mirrors set_active_dataset's tenant gate (see its docstring): this was
    the other caller-facing route V2_MULTI_TENANCY_PLAN.md Step 4 missed —
    it had no tenant_context dependency at all, so it listed every tenant's
    dataset ids and image/doc counts to anyone who called it, signed in or
    not. When `tenant_context` is present, the response is filtered down to
    that tenant's own dataset only. When it's None (sign-in not configured,
    or no token presented), behavior is unchanged — the single-admin flow
    this app started as still sees every dataset."""
    datasets = await sessions.list_datasets()
    active_ids = sessions.active_dataset_ids
    active_id = sessions.active_dataset_id

    if tenant_context is not None:
        own_id = tenant_context.tenant.default_dataset_id
        datasets = [d for d in datasets if d.dataset_id == own_id]
        active_ids = [i for i in active_ids if i == own_id]
        active_id = own_id if active_id == own_id else (active_ids[0] if active_ids else None)

    return {
        "active_dataset_id": active_id,
        "active_dataset_ids": active_ids,
        "datasets": [d.to_dict() for d in datasets],
    }


async def set_active_dataset(
    sessions: DatasetSessionManager, data: dict, *, tenant_context: Optional[TenantContext] = None,
) -> dict:
    """Replaces the whole active set. Accepts either `dataset_ids` (a list —
    the multi-dataset case) or a single `dataset_id` (back-compat).

    See V2_MULTI_TENANCY_PLAN.md Step 4's "standing dataset_routes bug":
    this is the one caller-supplied-dataset_id route fixed so far. When
    `tenant_context` is present (the caller sent a valid sign-in bearer
    token — see dependencies.get_optional_tenant_context), every
    requested id must equal that tenant's own default_dataset_id — a
    signed-in tenant can no longer switch this server's active dataset
    to another tenant's data by naming its id. When `tenant_context` is
    None (no token presented, or sign-in isn't configured on this
    deployment at all), behavior is unchanged from before: any existing
    dataset_id is selectable, same as the single-admin archival-tool
    flow this app started as.
    """
    raw_ids = data.get("dataset_ids")
    if isinstance(raw_ids, list) and raw_ids:
        dataset_ids = [str(d).strip() for d in raw_ids if str(d).strip()]
    else:
        single = (data.get("dataset_id") or "").strip()
        dataset_ids = [single] if single else []
    if not dataset_ids:
        raise ValidationError("dataset_id or dataset_ids is required")

    if tenant_context is not None:
        allowed = tenant_context.tenant.default_dataset_id
        if any(dataset_id != allowed for dataset_id in dataset_ids):
            raise ValidationError(
                f"signed-in tenants may only activate their own dataset ({allowed!r}) — "
                f"requested: {dataset_ids!r}"
            )

    bundles = await sessions.set_active_datasets(dataset_ids)
    statuses = [await bundle.status() for bundle in bundles]
    return {
        "active_dataset_id": sessions.active_dataset_id,
        "active_dataset_ids": sessions.active_dataset_ids,
        "datasets": statuses,
    }


async def merge_datasets(sessions: DatasetSessionManager, data: dict) -> dict:
    """No tenant_context param here on purpose: unlike list/set-active,
    there's no per-tenant version of "merge" that makes sense to expose to
    a signed-in end user — it's an operator tool (see scripts/merge_datasets.py)
    for combining archives, and letting a tenant name arbitrary source ids
    would let them splice another tenant's dataset into their own. The route
    now requires an admin bearer token (routes/dataset_routes.py) instead of
    a tenant one, so this stays admin-only rather than tenant-scoped."""
    sources = data.get("sources") or []
    target = (data.get("target") or "").strip()
    if not isinstance(sources, list) or not sources:
        raise ValidationError("sources must be a non-empty list of dataset ids")
    if not target:
        raise ValidationError("target is required")
    stats = await sessions.merge([str(s).strip() for s in sources], target)
    return {
        "active_dataset_id": sessions.active_dataset_id,
        "active_dataset_ids": sessions.active_dataset_ids,
        **stats.to_dict(),
    }
