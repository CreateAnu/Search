"""Regression test for CHANGES.md's "add() instead of upsert()" fix.

Before the fix, IndexingService (images) wrote new records with
`store.add()`, which raises if an id already exists — so re-running
indexing after a partial failure (or just re-running it at all, e.g. to
pick up files added since the last pass) errored instead of safely
updating. This pins the current, correct behavior: `index_folder` must
call `store.upsert()` and must never call `store.add()`, even implicitly
via a mock that happens to allow it.
"""
from __future__ import annotations

from pathlib import Path
from unittest.mock import AsyncMock

import pytest

from services.catalog import RecordCatalog
from services.indexing_service import IndexingService


class _FakeVectorStore:
    """Minimal VectorStore stand-in. Deliberately has no `add` method at
    all — if IndexingService's implementation ever regresses to calling
    `self._store.add(...)`, this raises AttributeError instead of
    silently accepting the call the way a full Mock/AsyncMock would."""

    def __init__(self):
        self.upsert = AsyncMock()

    async def get(self, ids=None, where=None, include=None):
        # No files already indexed — everything in this run is new.
        return {"ids": [], "metadatas": []}


class _FakeEmbedder:
    def embed_image_files(self, paths: list[str]) -> list[list[float]]:
        return [[0.1, 0.2, 0.3] for _ in paths]

    def embed_image_file(self, path: str) -> list[float]:
        return [0.1, 0.2, 0.3]


@pytest.mark.asyncio
async def test_index_folder_upserts_and_never_adds(tmp_path: Path):
    event_folder = tmp_path / "Founders Day Celebration Year 2011"
    event_folder.mkdir()
    (event_folder / "IMG_0001.jpg").write_bytes(b"not-a-real-jpeg-but-fine-for-this-test")

    store = _FakeVectorStore()
    catalog = RecordCatalog(tmp_path / "image_catalog.json")
    service = IndexingService(store, _FakeEmbedder(), catalog)

    stats = await service.index_folder(event_folder)

    assert stats.added == 1
    assert stats.failed == 0
    store.upsert.assert_awaited_once()
    _, kwargs = store.upsert.call_args
    assert kwargs["ids"] == ["Founders Day Celebration Year 2011/IMG_0001.jpg"]

    # The catalog record this leaves behind is what EventMatcher/AlbumService
    # read instead of re-scanning the store — confirm it actually landed.
    assert "Founders Day Celebration Year 2011/IMG_0001.jpg" in catalog.load()


@pytest.mark.asyncio
async def test_index_folder_is_safe_to_rerun_after_partial_failure(tmp_path: Path):
    """The whole point of upsert over add: re-running index_folder on a
    folder that partially succeeded before must not error, and must not
    re-embed files that are already indexed."""
    event_folder = tmp_path / "Founders Day Celebration Year 2011"
    event_folder.mkdir()
    (event_folder / "IMG_0001.jpg").write_bytes(b"already-indexed-file")
    (event_folder / "IMG_0002.jpg").write_bytes(b"new-file-this-run")

    store = _FakeVectorStore()
    already_id = "Founders Day Celebration Year 2011/IMG_0001.jpg"
    store.get = AsyncMock(return_value={"ids": [already_id], "metadatas": [{"folder_name": "Founders Day Celebration Year 2011"}]})

    catalog = RecordCatalog(tmp_path / "image_catalog.json")
    service = IndexingService(store, _FakeEmbedder(), catalog)

    stats = await service.index_folder(event_folder)

    assert stats.skipped == 1  # IMG_0001.jpg, already indexed
    assert stats.added == 1  # IMG_0002.jpg only
    store.upsert.assert_awaited_once()
    _, kwargs = store.upsert.call_args
    assert kwargs["ids"] == ["Founders Day Celebration Year 2011/IMG_0002.jpg"]
