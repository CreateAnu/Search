"""Semantic search over indexed document chunks.

A free-text query is checked against known document filenames first (see
DocNameMatcher, mirroring EventMatcher's role in image_search_service.py):
a query like "Q3 budget report" should surface
"Q3_Budget_Report_2020.pdf" even when the semantic embedding alone doesn't
rank it first. Literal filename matches are synthesized as distance-0.0
hits and merged with the semantic results, deduped by file_id — since 0.0
sorts before any real cosine distance, a name-matched file is always
ranked at the top, without ever excluding the rest of the semantic results.
"""
from __future__ import annotations

from typing import Optional

from fastapi.concurrency import run_in_threadpool

from services.models import DocHit
from services.embedding_providers import TextEmbeddingProvider
from services.hit_helpers import clamp_n_results, similarity_pct
from services.text_matching import DocNameMatcher
from services.vector_store import VectorStore
from utils.exceptions import EmptyCollectionError, ValidationError


class DocSearchService:
    """Semantic search over indexed document chunks, with literal filename
    matches boosted to the top (see module docstring)."""

    def __init__(self, doc_store: VectorStore, text_embedder: TextEmbeddingProvider,
                 max_n_results: int, default_threshold: float, dataset_id: str,
                 name_matcher: DocNameMatcher = None):
        self._store = doc_store
        self._embedder = text_embedder
        self._max_n_results = max_n_results
        self._default_threshold = default_threshold
        self._dataset_id = dataset_id
        if name_matcher is None:
            raise ValueError(
                "DocSearchService requires a DocNameMatcher — it now needs a doc "
                "RecordCatalog (see services/dataset_session.py), which this "
                "constructor has no store-only fallback for."
            )
        self._name_matcher = name_matcher

    async def search(self, query: str, n: int, folder_name: Optional[str],
                      threshold: Optional[float] = None) -> list[DocHit]:
        if not query.strip():
            raise ValidationError("empty query")
        if await self._store.count() == 0:
            raise EmptyCollectionError("doc_embeddings is empty — run doc_indexer.py first")

        threshold = self._default_threshold if threshold is None else threshold
        embedding = await run_in_threadpool(self._embedder.embed_text, query)
        where = {"folder_name": {"$eq": folder_name}} if folder_name else None
        n_results = await clamp_n_results(self._store, n, where, self._max_n_results)
        results = await self._store.query(
            embeddings=[embedding], n_results=n_results, where=where,
            include=["metadatas", "distances"],
        )

        # `threshold` only sets `match` (a display-only highlight flag) —
        # every chunk the store returned is kept and ranked, rather than an
        # uncalibrated cutoff silently dropping results before the person
        # ever sees them.
        best_per_file: dict[str, DocHit] = {}
        for chunk_id, distance, metadata in zip(
            results["ids"][0], results["distances"][0], results["metadatas"][0]
        ):
            file_id = metadata.get("file_id", chunk_id)
            if file_id in best_per_file and distance >= best_per_file[file_id].distance:
                continue
            best_per_file[file_id] = self._to_hit(chunk_id, metadata, distance, threshold)

        # Literal filename matches go in last, with distance forced to 0.0,
        # so they always rank first regardless of what's already in
        # best_per_file (0.0 < any real distance, and a dict write here
        # simply replaces a same-file_id semantic hit with the guaranteed
        # top-ranked one — see module docstring).
        for chunk_id, metadata in await self._name_matcher.match(query):
            if folder_name and metadata.get("folder_name") != folder_name:
                continue
            file_id = metadata.get("file_id", chunk_id)
            best_per_file[file_id] = self._to_hit(chunk_id, metadata, 0.0, threshold)

        return sorted(best_per_file.values(), key=lambda hit: hit.distance)

    def _to_hit(self, chunk_id: str, metadata: dict, distance: float, threshold: float) -> DocHit:
        return DocHit(
            dataset_id=self._dataset_id,
            id=chunk_id,
            file_id=metadata.get("file_id", chunk_id),
            filename=metadata.get("filename", ""),
            filepath=metadata.get("filepath", ""),
            folder_name=metadata.get("folder_name", ""),
            year=metadata.get("year", ""),
            doc_type=metadata.get("doc_type", ""),
            chunk_idx=metadata.get("chunk_idx", 0),
            chunk_total=metadata.get("chunk_total", 1),
            chunk_text=metadata.get("chunk_text", ""),
            similarity=similarity_pct(distance),
            distance=round(distance, 4),
            match=distance <= threshold,
            source_type=metadata.get("source_type", ""),
            description=metadata.get("description", ""),
        )
