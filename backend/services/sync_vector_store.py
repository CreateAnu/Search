"""Vector store abstraction over the underlying vector database (sync, pipeline-side).

Identical shape to `services/vector_store.py`, but synchronous — backed by
`chromadb.HttpClient` (still pointed at the standalone Chroma server, just
without an event loop). Used only by the CLI pipeline scripts under
`scripts/` (load_dataset.py, merge_datasets.py, delete_dataset.py,
calibrate_threshold.py, doc_indexer.py).

Per AGENTS.md Sec.2: "the ingestion pipeline can keep using the synchronous
HttpClient — it's a one-shot/batch process, not serving concurrent
requests, so there's no benefit to making it async." Kept as a separate
module (rather than one VectorStore class trying to be both) so neither
implementation has to guess which mode it's in.
"""
from __future__ import annotations

from abc import ABC, abstractmethod
from typing import Any, Optional


class VectorStore(ABC):
    @abstractmethod
    def count(self) -> int: ...

    @abstractmethod
    def get(self, ids: Optional[list] = None, where: Optional[dict] = None,
            include: Optional[list] = None) -> dict: ...

    @abstractmethod
    def query(self, embeddings: list, n_results: int, where: Optional[dict] = None,
              include: Optional[list] = None) -> dict: ...

    @abstractmethod
    def add(self, ids: list, embeddings: list, metadatas: list) -> None: ...

    @abstractmethod
    def upsert(self, ids: list, embeddings: list, metadatas: list) -> None:
        """Insert-or-update — see services/vector_store.py's `upsert()` for
        why ingestion call sites use this instead of `add()`."""
        ...

    @abstractmethod
    def update(self, ids: list, metadatas: list) -> None: ...

    @abstractmethod
    def delete(self, ids: list) -> None: ...

    @abstractmethod
    def get_all_with_embeddings(self) -> dict:
        """Fetch every record's ids, embeddings, and metadatas at once."""
        ...


class ChromaVectorStore(VectorStore):
    """Adapter around a synchronous chromadb collection (from HttpClient)."""

    def __init__(self, collection):
        self._collection = collection

    def count(self) -> int:
        return self._collection.count()

    def get(self, ids=None, where=None, include=None) -> dict:
        kwargs: dict[str, Any] = {"include": include or []}
        if ids is not None:
            kwargs["ids"] = ids
        if where is not None:
            kwargs["where"] = where
        return self._collection.get(**kwargs)

    def query(self, embeddings, n_results, where=None, include=None) -> dict:
        kwargs: dict[str, Any] = {
            "query_embeddings": embeddings,
            "n_results": max(1, n_results),
            "include": include or ["metadatas", "distances"],
        }
        if where is not None:
            kwargs["where"] = where
        return self._collection.query(**kwargs)

    def add(self, ids, embeddings, metadatas) -> None:
        self._collection.add(ids=ids, embeddings=embeddings, metadatas=metadatas)

    def upsert(self, ids, embeddings, metadatas) -> None:
        self._collection.upsert(ids=ids, embeddings=embeddings, metadatas=metadatas)

    def update(self, ids, metadatas) -> None:
        self._collection.update(ids=ids, metadatas=metadatas)

    def delete(self, ids) -> None:
        self._collection.delete(ids=ids)

    def get_all_with_embeddings(self) -> dict:
        return self._collection.get(limit=self._collection.count(), include=["embeddings", "metadatas"])
