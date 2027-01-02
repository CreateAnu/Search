"""Text-to-image and image-to-image search, including event/date-range
scoping and Nomic semantic-meaning ranking on top of that scope."""
from __future__ import annotations

from typing import Optional, Tuple

from fastapi.concurrency import run_in_threadpool

from services.models import TextSearchResult
from services.embedding_providers import ImageEmbeddingProvider, TextEmbeddingProvider
from services.description_search import find_by_description
from services.hit_helpers import clamp_n_results, image_hits_from_ids, image_hits_from_query_result
from services.relevance import RelevanceCutoff, apply_cutoff
from services.text_matching import EventMatcher, extract_year_range, semantic_residue
from services.vector_store import VectorStore
from utils.exceptions import EmptyCollectionError, ValidationError


class ImageSearchService:
    """Text-to-image and image-to-image search, including event/date-range scoping.

    A free-text query is parsed in two independent layers, applied in order:
      1. event    — a folder / recurring-event name ("founders day"), either a
                     single folder or, when a date range is present, every
                     folder of that event whose own year falls inside it
      2. meaning  — whatever text is left over once the above is stripped out
                     is used as a Nomic semantic query, either as the primary
                     ranking signal (no event matched) or as a rerank on top
                     of an already-scoped set ("founders day people smiling")
    """

    def __init__(
        self,
        image_store: VectorStore,
        text_embedder: TextEmbeddingProvider,
        image_embedder: ImageEmbeddingProvider,
        event_matcher: EventMatcher,
        max_n_results: int,
        dataset_id: str,
        cutoff: Optional[RelevanceCutoff] = None,
    ):
        self._cutoff = cutoff
        self._image_store = image_store
        self._text_embedder = text_embedder
        self._image_embedder = image_embedder
        self._event_matcher = event_matcher
        self._max_n_results = max_n_results
        self._dataset_id = dataset_id

    async def search_by_text(self, query: str, n: int, threshold: float) -> TextSearchResult:
        if not query.strip():
            raise ValidationError("empty query")
        if await self._image_store.count() == 0:
            raise EmptyCollectionError("collection is empty — index a folder first")

        # Explicit date range, e.g. "founders day from 2001 to 2009".
        remainder, year_range = extract_year_range(query)

        if year_range:
            matched_folders = await self._event_matcher.match_range(remainder, year_range)
        else:
            single = await self._event_matcher.match(remainder) if remainder else None
            matched_folders = [single] if single else []

        if year_range and not matched_folders:
            # A date range was explicitly requested but nothing in the
            # archive falls inside it — don't silently widen the search.
            return TextSearchResult(
                query=query, matched_folder=None, matched_folders=(), matched_year_range=year_range,
                hits=(),
            )

        consumed_phrases = list(matched_folders) + [self._event_matcher.stem(f) for f in matched_folders]
        residual = semantic_residue(remainder, consumed_phrases)

        if matched_folders:
            return await self._search_by_folders(query, matched_folders, year_range, residual, threshold, n)

        # Nothing recognized (no folder/event match) — plain semantic
        # search over the whole collection.
        embedding = await run_in_threadpool(self._text_embedder.embed_text, query)
        n_results = await clamp_n_results(self._image_store, n, None, self._max_n_results)
        results = await self._image_store.query(
            embeddings=[embedding], n_results=n_results, include=["metadatas", "distances"],
        )
        hits = image_hits_from_query_result(results, threshold, self._dataset_id)
        return TextSearchResult(
            query=query, matched_folder=None, matched_folders=(), matched_year_range=year_range,
            hits=tuple(apply_cutoff(
                await self._with_description_matches(hits, query, None), self._cutoff, "photos",
            )),
        )

    async def _with_description_matches(self, hits: list, query: str, folders: Optional[list]) -> list:
        """Puts photos whose description contains every word of the query
        first, whatever the meaning-based ranking made of them (see
        services/description_search.py). `folders` limits that to the
        albums the search was already scoped to."""
        found = await find_by_description(self._image_store, query)
        if not found["ids"]:
            return hits
        exact = image_hits_from_ids(found, self._dataset_id)
        if folders:
            exact = [h for h in exact if h.folder_name in folders]
        if not exact:
            return hits
        by_path = {h.filepath: h for h in hits}
        for h in exact:
            by_path[h.filepath] = h                       # distance 0.0: ranks first
        merged = sorted(by_path.values(), key=lambda h: (h.distance, h.filename))
        return merged

    async def _search_by_folders(
        self, original_query: str, matched_folders: list,
        year_range: Optional[Tuple[int, int]], residual: str, threshold: float, n: int,
    ) -> TextSearchResult:
        where = (
            {"folder_name": {"$in": matched_folders}} if len(matched_folders) > 1
            else {"folder_name": matched_folders[0]}
        )
        embedding = await run_in_threadpool(self._text_embedder.embed_text, original_query)
        n_results = await clamp_n_results(self._image_store, n, where, self._max_n_results)
        results = await self._image_store.query(
            embeddings=[embedding], n_results=n_results, where=where, include=["metadatas", "distances"],
        )
        matched_folder = matched_folders[0] if len(matched_folders) == 1 else None
        hits = image_hits_from_query_result(results, threshold, self._dataset_id)
        return TextSearchResult(
            query=original_query, matched_folder=matched_folder, matched_folders=tuple(matched_folders),
            matched_year_range=year_range,
            hits=tuple(await self._with_description_matches(hits, original_query, matched_folders)),
        )

    async def search_by_image(self, image_bytes: bytes, n: int, threshold: float,
                               folder_filter: Optional[str]) -> list:
        if await self._image_store.count() == 0:
            raise EmptyCollectionError("collection is empty — index a folder first")

        embedding = await run_in_threadpool(self._image_embedder.embed_image_bytes, image_bytes)
        where = {"folder_name": folder_filter} if folder_filter else None
        n_results = await clamp_n_results(self._image_store, n, where, self._max_n_results)
        results = await self._image_store.query(
            embeddings=[embedding], n_results=n_results, where=where,
            include=["metadatas", "distances"],
        )
        return image_hits_from_query_result(results, threshold, self._dataset_id)

    async def known_folders(self) -> list:
        return await self._event_matcher.known_folders()
