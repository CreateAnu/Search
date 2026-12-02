from __future__ import annotations

from typing import TYPE_CHECKING, Optional

from controllers.request_helpers import dataset_id_from_args, dataset_ids_from_args
from services.dataset_session import DatasetSessionManager

if TYPE_CHECKING:
    from services.tenancy.tenancy_service import TenantContext


async def list_doc_folders(
    sessions: DatasetSessionManager, args: dict, tenant_context: "Optional[TenantContext]" = None,
) -> dict:
    dataset_ids = dataset_ids_from_args(args, sessions, tenant_context)

    folders = []
    for dataset_id in dataset_ids:
        bundle = await sessions.get_or_build(dataset_id)
        folders.extend(await bundle.doc_library_service.list_folders())
    # folder_name first so same-named folders from different datasets sit
    # next to each other; dataset_id as the tiebreak keeps ordering stable —
    # mirrors album_controller.list_albums.
    folders.sort(key=lambda f: (f.folder_name, f.dataset_id))

    return {
        "folders": [f.to_dict() for f in folders],
        "count": len(folders),
        "dataset_ids": dataset_ids,
    }


async def list_documents(
    sessions: DatasetSessionManager, args: dict, tenant_context: "Optional[TenantContext]" = None,
) -> dict:
    folder_name = (args.get("folder_name") or "").strip()

    if folder_name:
        # Single-dataset: a folder's identity is (dataset_id, folder_name) —
        # see models.DocFolderSummary — so the caller must echo back the
        # dataset_id it got from GET /documents (falls back to the first
        # active dataset otherwise, e.g. when only one dataset is active).
        # Ignored outright for a signed-in tenant — see dataset_id_from_args.
        bundle = await sessions.get_or_build(dataset_id_from_args(args, sessions, tenant_context))
        hits = await bundle.doc_library_service.get_folder_documents(folder_name)
        return {
            "folder_name": folder_name,
            "count": len(hits),
            "hits": [h.to_dict() for h in hits],
        }

    # No folder_name — the flattened, every-file-across-every-folder view
    # used when Documents is opened directly, without picking a folder
    # first. Fans out across every active dataset, mirroring
    # list_doc_folders' multi-dataset behavior above.
    dataset_ids = dataset_ids_from_args(args, sessions, tenant_context)
    hits = []
    for dataset_id in dataset_ids:
        bundle = await sessions.get_or_build(dataset_id)
        hits.extend(await bundle.doc_library_service.list_all_documents())
    hits.sort(key=lambda h: h.filename)

    return {
        "folder_name": None,
        "count": len(hits),
        "hits": [h.to_dict() for h in hits],
        "dataset_ids": dataset_ids,
    }
