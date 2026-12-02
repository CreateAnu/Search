"""Regression test for CHANGES.md's "full-collection scans on every
request" fix. Before the fix, EventMatcher and DocNameMatcher called
`store.get()` with no `ids`/`where` filter — fetching every record in the
dataset — on every single text/doc search. The fix added
services/catalog.py as a small on-disk index these read from instead,
falling back to a one-time store scan only when the catalog doesn't
exist yet.

This pins both halves of that contract:
  1. once a catalog exists, known_folders()/known_files() must NOT touch
     the store at all;
  2. when the catalog is missing, the one-time backfill scan still works
     and leaves a catalog behind so it isn't needed again.
"""
from __future__ import annotations

from pathlib import Path
from unittest.mock import AsyncMock

import pytest

from services.catalog import RecordCatalog
from services.text_matching import DocNameMatcher, EventMatcher


class _StoreThatMustNotBeScanned:
    """`get`/`count` raise if called — used once a catalog already exists,
    where the whole point of the fix is that the store is never touched."""

    async def get(self, *args, **kwargs):
        raise AssertionError("store.get() was called — catalog fast path regressed to a full scan")

    async def count(self, *args, **kwargs):
        raise AssertionError("store.count() was called — catalog fast path regressed to a full scan")


@pytest.mark.asyncio
async def test_event_matcher_skips_store_when_catalog_exists(tmp_path: Path):
    catalog_path = tmp_path / "image_catalog.json"
    catalog = RecordCatalog(catalog_path)
    catalog.upsert_many({
        "Founders Day Celebration Year 2011/IMG_0001.jpg": {
            "filepath": "x", "filename": "IMG_0001.jpg",
            "folder_name": "Founders Day Celebration Year 2011", "year": 2011,
        },
    })
    assert catalog.exists()

    matcher = EventMatcher(_StoreThatMustNotBeScanned(), catalog)
    folders = await matcher.known_folders()

    assert folders == ["Founders Day Celebration Year 2011"]


@pytest.mark.asyncio
async def test_doc_name_matcher_skips_store_when_catalog_exists(tmp_path: Path):
    catalog_path = tmp_path / "doc_catalog.json"
    catalog = RecordCatalog(catalog_path)
    catalog.upsert_many({
        "Board Minutes 2019/minutes.txt": {
            "filepath": "x", "filename": "minutes.txt",
            "folder_name": "Board Minutes 2019", "year": 2019,
        },
    })
    assert catalog.exists()

    matcher = DocNameMatcher(_StoreThatMustNotBeScanned(), catalog)
    files = await matcher.known_files()

    assert "Board Minutes 2019/minutes.txt" in files
    chunk_id, metadata = files["Board Minutes 2019/minutes.txt"]
    assert metadata["folder_name"] == "Board Minutes 2019"


@pytest.mark.asyncio
async def test_event_matcher_backfills_once_when_catalog_missing(tmp_path: Path):
    catalog_path = tmp_path / "image_catalog.json"
    catalog = RecordCatalog(catalog_path)
    assert not catalog.exists()

    store = AsyncMock()
    store.count = AsyncMock(return_value=1)
    store.get = AsyncMock(return_value={
        "ids": ["Founders Day Celebration Year 2011/IMG_0001.jpg"],
        "metadatas": [{
            "filepath": "x", "filename": "IMG_0001.jpg",
            "folder_name": "Founders Day Celebration Year 2011", "year": 2011,
        }],
    })

    matcher = EventMatcher(store, catalog)
    folders = await matcher.known_folders()

    assert folders == ["Founders Day Celebration Year 2011"]
    store.get.assert_awaited_once()  # exactly one backfill scan, not per-call
    assert catalog.exists()  # left behind so the next call skips the store entirely
