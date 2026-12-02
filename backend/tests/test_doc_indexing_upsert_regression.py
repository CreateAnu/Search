"""Regression test for CHANGES.md's "add() instead of upsert()" fix,
doc-indexing side. Mirrors test_indexing_upsert_regression.py's image
case: DocIndexingService.index_folder must write via `store.upsert()`,
never `store.add()`.
"""
from __future__ import annotations

from pathlib import Path
from unittest.mock import AsyncMock

import pytest

from services.catalog import RecordCatalog
from services.doc_indexing_service import DocIndexingService


class _FakeVectorStore:
    """No `add` method on purpose — see test_indexing_upsert_regression.py's
    identical stand-in for why."""

    def __init__(self):
        self.upsert = AsyncMock()

    async def get(self, ids=None, where=None, include=None):
        # _already_indexed() checks this per file — nothing indexed yet.
        return {"ids": [], "metadatas": []}


class _FakeTextEmbedder:
    def embed_documents(self, chunks: list[str]) -> list[list[float]]:
        return [[0.1, 0.2, 0.3] for _ in chunks]

    def embed_document(self, chunk: str) -> list[float]:
        return [0.1, 0.2, 0.3]


@pytest.mark.asyncio
async def test_doc_index_folder_upserts_and_never_adds(tmp_path: Path):
    doc_folder = tmp_path / "Board Minutes 2019"
    doc_folder.mkdir()
    (doc_folder / "minutes.txt").write_text(
        "This is a short set of board meeting minutes for the archive.",
        encoding="utf-8",
    )

    store = _FakeVectorStore()
    catalog = RecordCatalog(tmp_path / "doc_catalog.json")
    service = DocIndexingService(store, _FakeTextEmbedder(), catalog)

    stats = await service.index_folder(doc_folder)

    assert stats.added == 1
    assert stats.failed == 0
    store.upsert.assert_awaited_once()
    _, kwargs = store.upsert.call_args
    assert kwargs["ids"] == ["Board Minutes 2019/minutes.txt::0000"]

    # One catalog record per FILE, not per chunk (see the service's own
    # docstring) — confirm DocNameMatcher would actually see this file.
    catalog_records = catalog.load()
    assert "Board Minutes 2019/minutes.txt" in catalog_records
    assert catalog_records["Board Minutes 2019/minutes.txt"]["folder_name"] == "Board Minutes 2019"
