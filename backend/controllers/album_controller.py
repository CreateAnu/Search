from __future__ import annotations

from typing import TYPE_CHECKING, Optional

from controllers.request_helpers import dataset_id_from_args, dataset_ids_from_args
from services.dataset_session import DatasetSessionManager

if TYPE_CHECKING:
    from services.tenancy.tenancy_service import TenantContext


async def list_albums(
    sessions: DatasetSessionManager, args: dict, tenant_context: "Optional[TenantContext]" = None,
) -> dict:
    dataset_ids = dataset_ids_from_args(args, sessions, tenant_context)

    albums = []
    for dataset_id in dataset_ids:
        bundle = await sessions.get_or_build(dataset_id)
        albums.extend(await bundle.album_service.list_albums())
    # folder_name first so same-named albums from different datasets sit
    # next to each other; dataset_id as the tiebreak keeps ordering stable.
    albums.sort(key=lambda a: (a.folder_name, a.dataset_id))

    return {
        "albums": [a.to_dict() for a in albums],
        "count": len(albums),
        "dataset_ids": dataset_ids,
    }


async def get_album_photos(
    sessions: DatasetSessionManager, args: dict, tenant_context: "Optional[TenantContext]" = None,
) -> dict:
    # Single-dataset: an album's identity is (dataset_id, folder_name) — see
    # models.AlbumSummary — so the caller must echo back the dataset_id it
    # got from GET /albums (falls back to the first active dataset
    # otherwise, e.g. when only one dataset is active). Ignored outright
    # for a signed-in tenant — see dataset_id_from_args.
    bundle = await sessions.get_or_build(dataset_id_from_args(args, sessions, tenant_context))
    folder_name = (args.get("folder_name") or "").strip()
    hits = await bundle.album_service.get_album_photos(folder_name)
    return {
        "folder_name": folder_name,
        "count": len(hits),
        "hits": [h.to_dict() for h in hits],
    }
