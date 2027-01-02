"""Shared helpers for turning raw vector-store results into ImageHit objects,
plus the cross-dataset merge/rank helpers used when more than one dataset is
active at once.

Pulled out of the old monolithic services.py so that image_search_service.py,
album_service.py, and doc_search_service.py can each depend on this small,
side-effect-free module instead of importing from one another.
"""
from __future__ import annotations

from typing import Optional, TypeVar

from services.models import ImageHit, TextSearchResult
from services.photo_rotation import saved_rotation
from services.vector_store import VectorStore

_Hit = TypeVar("_Hit")  # ImageHit or DocHit — anything with a `.distance` field


async def clamp_n_results(store: VectorStore, requested_n: int, where: Optional[dict], max_n: int) -> int:
    """Never ask the store for more results than actually exist for a filter."""
    requested_n = max(1, min(requested_n, max_n))
    if not where:
        count = await store.count()
        return max(1, min(requested_n, max(count, 1)))
    result = await store.get(where=where, include=[])
    matching_count = len(result["ids"])
    return 1 if matching_count == 0 else min(requested_n, matching_count)


def similarity_pct(distance: float) -> float:
    """Cosine distance -> a 0-100 similarity percentage for display.

    Nomic embeddings (like any cosine-based vectors) can produce a distance
    outside the tidy little band CLIP tended to sit in — clamping here keeps
    the number a person actually sees pinned to a sane 0-100% instead of
    occasionally showing something like "-14.0%" or "137.0%".
    """
    return round(max(0.0, min(1.0, 1.0 - distance)) * 100, 1)


def dedupe_hits_by_filepath(hits: list[ImageHit]) -> list[ImageHit]:
    best: dict[str, ImageHit] = {}
    for hit in hits:
        current = best.get(hit.filepath)
        if current is None or hit.distance < current.distance:
            best[hit.filepath] = hit
    return list(best.values())


def image_hits_from_query_result(results: dict, threshold: float, dataset_id: str) -> list[ImageHit]:
    """Build ImageHits from a vector-store query, ranked by distance.

    `threshold` no longer excludes anything — it only sets the `match` flag
    used by the frontend to highlight/de-emphasize a card (see
    css-results.css: `.card.match` vs `.card:not(.match)`, both of which are
    rendered). Every candidate the store returned comes back, so a person can
    see the full, honestly-ranked result set and judge relevance for
    themselves instead of having an uncalibrated cutoff quietly shrink it.
    """
    all_hits = [
        ImageHit(
            dataset_id=dataset_id,
            id=file_id,
            filepath=metadata.get("filepath", ""),
            filename=metadata.get("filename", file_id),
            drive_url=metadata.get("drive_url", ""),
            modality="image",
            year=metadata.get("year", ""),
            folder_name=metadata.get("folder_name", ""),
            event=metadata.get("event", ""),
            similarity=similarity_pct(distance),
            distance=round(distance, 4),
            match=distance <= threshold,
            description=metadata.get("description", ""),
            rotation=saved_rotation(metadata),
        )
        for file_id, distance, metadata in zip(
            results["ids"][0], results["distances"][0], results["metadatas"][0]
        )
    ]
    hits = dedupe_hits_by_filepath(all_hits)
    hits.sort(key=lambda h: h.distance)
    return hits


def image_hits_from_ids(get_result: dict, dataset_id: str) -> list[ImageHit]:
    return [
        ImageHit(
            dataset_id=dataset_id,
            id=file_id,
            filepath=metadata.get("filepath", ""),
            filename=metadata.get("filename", file_id),
            drive_url=metadata.get("drive_url", ""),
            modality="image",
            year=metadata.get("year", ""),
            folder_name=metadata.get("folder_name", ""),
            event=metadata.get("event", ""),
            similarity=100.0,
            distance=0.0,
            match=True,
            description=metadata.get("description", ""),
            rotation=saved_rotation(metadata),
        )
        for file_id, metadata in zip(get_result["ids"], get_result["metadatas"])
    ]


# ── cross-dataset merge/rank ──────────────────────────────────────────────
# Used only when more than one dataset is active at once: each dataset's
# search service is queried independently (it has no idea any other dataset
# exists), and the per-dataset result lists are combined here. This is pure
# result-shaping — it never touches a vector store — so it lives alongside
# the single-dataset hit builders rather than inside any one search service.

def merge_ranked_hits(hits_lists: list[list[_Hit]], limit: int) -> list[_Hit]:
    """Flatten hit lists from N datasets into one, ranked by distance
    (ascending — lower distance is a better match), truncated to `limit`.
    Works for both ImageHit and DocHit since both carry a `.distance`."""
    combined = [hit for hits in hits_lists for hit in hits]
    combined.sort(key=lambda hit: hit.distance)
    return combined[:limit] if limit else combined


def merge_text_search_results(query: str, results: list[TextSearchResult], limit: int) -> TextSearchResult:
    """Combine per-dataset TextSearchResult objects into one merged result.

    Folder matches are unioned (dedup, first-seen order) across datasets
    rather than picked from a single one, since the same query can
    legitimately match different folders in different datasets (e.g.
    "founders day" exists as a folder in two datasets). The back-compat
    singular field (matched_folder) is only populated when the union
    collapses to exactly one value, matching its existing single-dataset
    semantics.
    """
    if len(results) == 1:
        return results[0]

    folders: list[str] = []
    year_range = None
    all_hits: list[ImageHit] = []

    for result in results:
        for folder in result.matched_folders:
            if folder not in folders:
                folders.append(folder)
        if year_range is None and result.matched_year_range:
            year_range = result.matched_year_range
        all_hits.extend(result.hits)

    all_hits.sort(key=lambda hit: hit.distance)
    hits = tuple(all_hits[:limit]) if limit else tuple(all_hits)

    return TextSearchResult(
        query=query,
        matched_folder=folders[0] if len(folders) == 1 else None,
        matched_folders=tuple(folders),
        matched_year_range=year_range,
        hits=hits,
    )
