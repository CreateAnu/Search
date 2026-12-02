"""Folder-based album browsing.

An "album" is not a new persisted entity — it's the folder_name grouping
that already exists on every image's metadata since indexing
(see IndexingService.index_folder). This service just adds the two
things that were missing: listing the distinct groups (with a count and
a cover photo), and fetching every photo in one group without needing a
search query.
"""
from __future__ import annotations

from typing import Optional

from services.models import AlbumSummary, ImageHit
from services.catalog import RecordCatalog
from services.hit_helpers import image_hits_from_ids
from services.vector_store import VectorStore
from utils.exceptions import ValidationError


class AlbumService:
    """Groups already-indexed photos by folder_name into browsable albums.

    `list_albums()` used to call `store.get(include=["metadatas"])` with no
    `where`/`ids` — a full collection scan — on every single page load
    (see services/catalog.py's docstring). It now reads from the image
    catalog instead, falling back to a one-time backfill scan only for a
    dataset indexed before the catalog existed.
    """

    def __init__(self, image_store: VectorStore, image_catalog: RecordCatalog, dataset_id: str):
        self._store = image_store  # still used by get_album_photos, and for backfill below
        self._catalog = image_catalog
        self._dataset_id = dataset_id

    async def list_albums(self) -> list[AlbumSummary]:
        if not self._catalog.exists():
            await self._backfill_from_store()

        groups = self._catalog.folders()
        albums = []
        for folder_name, records in groups.items():
            records = sorted(records, key=lambda r: r.get("filename", ""))
            cover = records[0]
            albums.append(AlbumSummary(
                dataset_id=self._dataset_id,
                folder_name=folder_name,
                year=cover.get("year", "unknown"),
                count=len(records),
                cover_filepath=cover.get("filepath", ""),
                cover_filename=cover.get("filename", ""),
            ))

        return sorted(albums, key=lambda a: a.folder_name)

    async def _backfill_from_store(self) -> None:
        """One-time recovery path for a dataset indexed before the catalog
        existed — see EventMatcher._backfill_from_store in
        services/text_matching.py, same idea."""
        if await self._store.count() == 0:
            return
        result = await self._store.get(include=["metadatas"])
        records = {}
        for file_id, metadata in zip(result["ids"], result["metadatas"]):
            folder_name = metadata.get("folder_name")
            if not folder_name:
                continue
            records[file_id] = {
                "filepath": metadata.get("filepath", ""),
                "filename": metadata.get("filename", file_id),
                "folder_name": folder_name,
                "year": metadata.get("year", "unknown"),
            }
        self._catalog.upsert_many(records)

    async def get_album_photos(self, folder_name: str) -> list[ImageHit]:
        if not folder_name:
            raise ValidationError("folder_name is required")
        if await self._store.count() == 0:
            return []

        result = await self._store.get(where={"folder_name": folder_name}, include=["metadatas"])
        if not result["ids"]:
            return []

        hits = image_hits_from_ids(result, self._dataset_id)
        return sorted(hits, key=lambda h: h.filename)
