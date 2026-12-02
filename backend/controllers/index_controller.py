from __future__ import annotations

from pathlib import Path
from typing import TYPE_CHECKING, Optional

from controllers.request_helpers import dataset_id_from_json
from services.dataset_session import DatasetSessionManager
from utils.exceptions import ValidationError

if TYPE_CHECKING:
    from services.tenancy.tenancy_service import TenantContext


async def index_folder(
    sessions: DatasetSessionManager, data: dict, tenant_context: "Optional[TenantContext]" = None,
) -> dict:
    bundle = await sessions.get_or_build(dataset_id_from_json(data, sessions, tenant_context))
    folder = data.get("folder", "").strip()
    if not folder:
        raise ValidationError("folder is required")
    stats = await bundle.indexing_service.index_folder(Path(folder), drive_refs=data.get("drive_refs"))
    return {**stats.to_dict(), "total": await bundle.image_store.count()}


async def index_all(
    sessions: DatasetSessionManager, data: dict, tenant_context: "Optional[TenantContext]" = None,
) -> dict:
    bundle = await sessions.get_or_build(dataset_id_from_json(data, sessions, tenant_context))
    root = data.get("root", "").strip()
    if not root:
        raise ValidationError("root is required")
    results = await bundle.indexing_service.index_all_subfolders(Path(root))
    return {
        "folders_processed": len(results),
        "total_added": sum(r.added for r in results),
        "total": await bundle.image_store.count(),
        "details": [r.to_dict() for r in results],
    }


async def index_doc_folder(
    sessions: DatasetSessionManager, data: dict, tenant_context: "Optional[TenantContext]" = None,
) -> dict:
    bundle = await sessions.get_or_build(dataset_id_from_json(data, sessions, tenant_context))
    folder = data.get("folder", "").strip()
    if not folder:
        raise ValidationError("folder is required")
    stats = await bundle.doc_indexing_service.index_folder(Path(folder), drive_refs=data.get("drive_refs"))
    return {**stats.to_dict(), "total": await bundle.doc_store.count()}


async def index_doc_all(
    sessions: DatasetSessionManager, data: dict, tenant_context: "Optional[TenantContext]" = None,
) -> dict:
    bundle = await sessions.get_or_build(dataset_id_from_json(data, sessions, tenant_context))
    root = data.get("root", "").strip()
    if not root:
        raise ValidationError("root is required")
    results = await bundle.doc_indexing_service.index_all_subfolders(Path(root))
    return {
        "folders_processed": len(results),
        "total_added": sum(r.added for r in results),
        "total": await bundle.doc_store.count(),
        "details": [r.to_dict() for r in results],
    }
