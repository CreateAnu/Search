"""Status, folder-listing, and cleanup controllers.

Controllers are intentionally thin: take whatever the route already
parsed off the request (query args / JSON body, as a plain dict), call
one service method, hand back a plain dict for the route to return as
JSON. No business logic lives here.
"""
from __future__ import annotations

from typing import TYPE_CHECKING, Optional

from controllers.request_helpers import dataset_id_from_args, dataset_ids_from_args
from services.dataset_session import DatasetSessionManager

if TYPE_CHECKING:
    from services.tenancy.tenancy_service import TenantContext


# get_status/list_folders take tenant_context the same optional way
# controllers/dataset_controller.py's list_datasets does (see that
# function's docstring): GET /status is the header's "N images · M
# docs" counter, fetched unconditionally on every page load, signed in
# or not — so it can't hard-require a token the way require_tenant_context
# would. When a signed-in tenant's token IS presented (see
# routes/status_routes.py), the counts are scoped to that tenant's own
# dataset instead of the whole server's pooled active set; when it's
# absent, behavior is unchanged from before this parameter existed.
async def get_status(
    sessions: DatasetSessionManager, args: dict, device: str, model_name: str,
    tenant_context: "Optional[TenantContext]" = None,
) -> dict:
    dataset_ids = dataset_ids_from_args(args, sessions, tenant_context)
    per_dataset = [await (await sessions.get_or_build(dataset_id)).status() for dataset_id in dataset_ids]
    return {
        "active_dataset_id": dataset_ids[0],
        "active_dataset_ids": dataset_ids,
        "count": sum(d["count"] for d in per_dataset),
        "doc_count": sum(d["doc_count"] for d in per_dataset),
        "datasets": per_dataset,
        "device": device,
        "model": model_name,
    }


async def list_folders(
    sessions: DatasetSessionManager, args: dict, tenant_context: "Optional[TenantContext]" = None,
) -> dict:
    dataset_ids = dataset_ids_from_args(args, sessions, tenant_context)
    folders: list[str] = []
    for dataset_id in dataset_ids:
        bundle = await sessions.get_or_build(dataset_id)
        for folder in await bundle.image_search_service.known_folders():
            if folder not in folders:
                folders.append(folder)
    return {"folders": folders, "count": len(folders), "dataset_ids": dataset_ids}


async def cleanup_stale(sessions: DatasetSessionManager, args: dict) -> dict:
    # Not used by the frontend — left as a single-dataset operation,
    # falling back to the first active dataset.
    bundle = await sessions.get_or_build(dataset_id_from_args(args, sessions))
    return await bundle.indexing_service.cleanup_stale_records()
