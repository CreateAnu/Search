"""Vector store abstraction over the underlying vector database (async, API-side).

Services depend on this interface instead of a specific `chromadb`
collection. The storage backend (e.g. Chroma, Qdrant, pgvector) can be
swapped by writing one new adapter, with zero changes to the services or
routes that use it.

This is the *async* implementation, backed by `chromadb.AsyncHttpClient`
talking to a standalone Chroma server (see AGENTS.md Sec.1/Sec.4) — every
method here is a coroutine because the underlying AsyncHttpClient
collection methods are coroutines. This is what the live FastAPI app uses
(via DatasetRegistry / DatasetSessionManager).

The CLI pipeline scripts (load_dataset.py, merge_datasets.py,
delete_dataset.py, calibrate_threshold.py, doc_indexer.py) are one-shot
batch processes, not concurrent request handlers, so they keep using the
plain synchronous `VectorStore`/`ChromaVectorStore` in
`services/sync_vector_store.py` instead (see AGENTS.md Sec.2 — "the
ingestion pipeline can keep using the synchronous HttpClient").
"""
from __future__ import annotations

from abc import ABC, abstractmethod
from typing import Any, Optional


class VectorStore(ABC):
    @abstractmethod
    async def count(self) -> int: ...

    @abstractmethod
    async def get(self, ids: Optional[list] = None, where: Optional[dict] = None,
                   include: Optional[list] = None) -> dict: ...

    @abstractmethod
    async def query(self, embeddings: list, n_results: int, where: Optional[dict] = None,
                     include: Optional[list] = None) -> dict: ...

    @abstractmethod
    async def add(self, ids: list, embeddings: list, metadatas: list) -> None: ...

    @abstractmethod
    async def upsert(self, ids: list, embeddings: list, metadatas: list) -> None:
        """Insert-or-update. Ingestion call sites use this, not `add()` —
        `add()` raises on an id that already exists, which makes a
        re-indexing run (or a partially-failed batch retried) an error
        instead of a safe no-op/update (see AGENTS.md anti-pattern
        checklist: "add() used for ingestion instead of upsert()").
        """
        ...

    @abstractmethod
    async def update(self, ids: list, metadatas: list) -> None: ...

    @abstractmethod
    async def delete(self, ids: list) -> None: ...

    async def update_embeddings(self, ids: list, embeddings: list, metadatas: list) -> None:
        """Replace both the vector and the metadata of rows that already
        exist, leaving everything else about the row (the stored file
        bytes, content type) untouched — which `upsert` does NOT do (it
        rewrites the whole row). Not abstract: only the Postgres adapter
        the API actually runs on implements it; the old Chroma/sync
        adapters never need it."""
        raise NotImplementedError(f"{type(self).__name__} cannot update embeddings in place")

    async def match_descriptions(self, terms: list, limit: int = 100) -> dict:
        """Rows whose `description` metadata contains every term
        (case-insensitive substring) — see services/description_search.py.
        Generic version: scans the metadata in Python. The Postgres adapter
        overrides it with a single indexed-friendly query."""
        from services.description_search import description_contains
        got = await self.get(include=["metadatas"])
        ids, metas = [], []
        for row_id, meta in zip(got["ids"], got["metadatas"]):
            if description_contains((meta or {}).get("description"), terms):
                ids.append(row_id)
                metas.append(meta)
                if len(ids) >= limit:
                    break
        return {"ids": ids, "metadatas": metas}

    @abstractmethod
    async def get_all_with_embeddings(self) -> dict:
        """Fetch every record's ids, embeddings, and metadatas at once.

        Kept as an explicit method (rather than callers passing a huge
        ``limit`` into ``get``) so the "give me everything" access pattern
        used by merge is visible in the interface and easy to fake in
        tests.
        """
        ...


class ChromaVectorStore(VectorStore):
    """Adapter around an async chromadb collection (from AsyncHttpClient)."""

    def __init__(self, collection):
        self._collection = collection

    async def count(self) -> int:
        return await self._collection.count()

    async def get(self, ids=None, where=None, include=None) -> dict:
        kwargs: dict[str, Any] = {"include": include or []}
        if ids is not None:
            kwargs["ids"] = ids
        if where is not None:
            kwargs["where"] = where
        return await self._collection.get(**kwargs)

    async def query(self, embeddings, n_results, where=None, include=None) -> dict:
        kwargs: dict[str, Any] = {
            "query_embeddings": embeddings,
            "n_results": max(1, n_results),
            "include": include or ["metadatas", "distances"],
        }
        if where is not None:
            kwargs["where"] = where
        return await self._collection.query(**kwargs)

    async def add(self, ids, embeddings, metadatas) -> None:
        await self._collection.add(ids=ids, embeddings=embeddings, metadatas=metadatas)

    async def upsert(self, ids, embeddings, metadatas) -> None:
        await self._collection.upsert(ids=ids, embeddings=embeddings, metadatas=metadatas)

    async def update(self, ids, metadatas) -> None:
        await self._collection.update(ids=ids, metadatas=metadatas)

    async def delete(self, ids) -> None:
        await self._collection.delete(ids=ids)

    async def get_all_with_embeddings(self) -> dict:
        n = await self._collection.count()
        return await self._collection.get(limit=n, include=["embeddings", "metadatas"])
