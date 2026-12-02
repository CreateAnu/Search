"""Search controllers.

Text/Image/Doc search run against *every* active (or explicitly
requested) dataset and merge the results back into one ranked list —
each dataset's search service has no idea any other dataset exists, so
the fan-out and merge happen here.
"""
from __future__ import annotations

from typing import TYPE_CHECKING, Optional

from controllers.request_helpers import dataset_ids_from_form, dataset_ids_from_json
from services.dataset_session import DatasetSessionManager
from services.hit_helpers import merge_ranked_hits, merge_text_search_results
from utils.exceptions import EmptyCollectionError, ValidationError

if TYPE_CHECKING:
    from services.tenancy.tenancy_service import TenantContext


async def search_text(
    sessions: DatasetSessionManager, data: dict, tenant_context: "Optional[TenantContext]" = None,
) -> dict:
    query = data.get("query", "").strip()
    if not query:
        raise ValidationError("empty query")
    n = int(data.get("n", 8))
    threshold = float(data.get("threshold", sessions.default_image_threshold))
    dataset_ids = dataset_ids_from_json(data, sessions, tenant_context)

    bundles = {dataset_id: await sessions.get_or_build(dataset_id) for dataset_id in dataset_ids}
    results = []
    for dataset_id in dataset_ids:
        try:
            results.append((dataset_id, await bundles[dataset_id].image_search_service.search_by_text(query, n, threshold)))
        except EmptyCollectionError:
            continue  # this dataset just has nothing indexed yet — skip it, not the whole search
    if not results:
        raise EmptyCollectionError("collection is empty — index a folder first")

    return merge_text_search_results(query, [result for _, result in results], n).to_dict()


async def search_image(
    sessions: DatasetSessionManager, image_bytes: bytes, form: dict,
    tenant_context: "Optional[TenantContext]" = None,
) -> dict:
    n = int(form.get("n", 8))
    threshold = float(form.get("threshold", sessions.default_image_threshold))
    folder_filter = (form.get("folder_filter") or "").strip() or None
    dataset_ids = dataset_ids_from_form(form, sessions, tenant_context)

    hits_lists = []
    for dataset_id in dataset_ids:
        bundle = await sessions.get_or_build(dataset_id)
        try:
            hits_lists.append(await bundle.image_search_service.search_by_image(
                image_bytes, n, threshold, folder_filter
            ))
        except EmptyCollectionError:
            continue
    if not hits_lists:
        raise EmptyCollectionError("collection is empty — index a folder first")

    hits = merge_ranked_hits(hits_lists, n)
    return {"hits": [hit.to_dict() for hit in hits]}


async def search_doc(
    sessions: DatasetSessionManager, data: dict, tenant_context: "Optional[TenantContext]" = None,
) -> dict:
    query = data.get("query", "").strip()
    if not query:
        raise ValidationError("empty query")
    n = int(data.get("n", 8))
    folder_name = data.get("folder_name", "").strip() or None
    threshold = float(data.get("threshold", sessions.default_doc_threshold))
    dataset_ids = dataset_ids_from_json(data, sessions, tenant_context)

    hits_lists = []
    for dataset_id in dataset_ids:
        bundle = await sessions.get_or_build(dataset_id)
        try:
            hits_lists.append(await bundle.doc_search_service.search(query, n, folder_name, threshold))
        except EmptyCollectionError:
            continue
    if not hits_lists:
        raise EmptyCollectionError("doc_embeddings is empty — run doc_indexer.py first")

    hits = merge_ranked_hits(hits_lists, n)
    return {"query": query, "count": len(hits), "hits": [hit.to_dict() for hit in hits]}
