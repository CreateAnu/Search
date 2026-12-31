"""Folder-based document library browsing.

Mirrors services/album_service.py, but for indexed documents instead of
photos. `doc_embeddings` already carries `folder_name` on every chunk
(see DocIndexingService.index_folder), so — just like an "album" — a
document-library "folder" is not a new persisted entity, only a grouping
that already exists.

The one wrinkle photos don't have: one file fans out into many chunk
records (DocSearchService already collapses this for search hits — see
its module docstring). Browsing needs the same collapse, so every method
here dedupes by `file_id` before building a folder count or a file card,
otherwise a 40-chunk PDF would show up as 40 folder entries instead of 1.
"""
from __future__ import annotations

from typing import Dict, List, Tuple

from models import DocFolderSummary, DocHit
from services.catalog import RecordCatalog
from services.vector_store import VectorStore
from utils.exceptions import ValidationError


class DocLibraryService:
    """Groups already-indexed document chunks by folder_name/file_id into
    browsable folders and whole-file cards.

    `list_folders()` and `list_all_documents()` used to call
    `store.get(include=["metadatas"])` with no `where`/`ids` — a full
    collection scan — on every page load (see services/catalog.py's
    docstring). They now read from the doc catalog instead (which already
    holds one record per file, not per chunk — see DocIndexingService),
    falling back to a one-time backfill scan only for a dataset indexed
    before the catalog existed. `get_folder_documents` already used a
    scoped `where={"folder_name": ...}` query, which is not this
    anti-pattern, and is unchanged.
    """

    def __init__(self, doc_store: VectorStore, doc_catalog: RecordCatalog, dataset_id: str):
        self._store = doc_store  # still used by get_folder_documents, and for backfill below
        self._catalog = doc_catalog
        self._dataset_id = dataset_id

    async def list_folders(self) -> List[DocFolderSummary]:
        if not self._catalog.exists():
            await self._backfill_from_store()

        groups = self._catalog.folders()
        folders = []
        for folder_name, files in groups.items():
            doc_types = tuple(sorted({f.get("doc_type", "") for f in files if f.get("doc_type")}))
            folders.append(DocFolderSummary(
                dataset_id=self._dataset_id,
                folder_name=folder_name,
                year=files[0].get("year", "unknown"),
                count=len(files),
                doc_types=doc_types,
            ))

        return sorted(folders, key=lambda f: f.folder_name)

    async def get_folder_documents(self, folder_name: str) -> List[DocHit]:
        if not folder_name:
            raise ValidationError("folder_name is required")
        if await self._store.count() == 0:
            return []

        result = await self._store.get(where={"folder_name": folder_name}, include=["metadatas"])
        return self._collapse_to_hits(result)

    async def list_all_documents(self) -> List[DocHit]:
        """Every indexed file across every folder, one card per file — the
        flattened view used when Documents is opened directly, skipping the
        intermediate per-folder grid (see features/documents/documents.js:
        loadAllDocuments)."""
        if not self._catalog.exists():
            await self._backfill_from_store()

        hits = [self._hit_from_catalog_record(file_id, record)
                for file_id, record in self._catalog.load().items()]
        return sorted(hits, key=lambda h: h.filename)

    async def _backfill_from_store(self) -> None:
        """One-time recovery path for a dataset indexed before the catalog
        existed — see EventMatcher._backfill_from_store in
        services/text_matching.py, same idea, collapsing chunk-level
        records down to one representative (lowest chunk_idx) record per
        file_id."""
        if await self._store.count() == 0:
            return
        result = await self._store.get(include=["metadatas"])
        by_file: Dict[str, dict] = {}
        for chunk_id, metadata in zip(result["ids"], result["metadatas"]):
            file_id = metadata.get("file_id", chunk_id)
            existing = by_file.get(file_id)
            if existing is None or metadata.get("chunk_idx", 0) < existing.get("chunk_idx", 0):
                by_file[file_id] = {**metadata, "chunk_id": chunk_id, "file_id": file_id}
        self._catalog.upsert_many(by_file)

    def _hit_from_catalog_record(self, file_id: str, record: dict) -> DocHit:
        return DocHit(
            dataset_id=self._dataset_id,
            id=record.get("chunk_id", file_id),
            file_id=file_id,
            filename=record.get("filename", ""),
            filepath=record.get("filepath", ""),
            folder_name=record.get("folder_name", ""),
            year=record.get("year", ""),
            doc_type=record.get("doc_type", ""),
            chunk_idx=record.get("chunk_idx", 0),
            chunk_total=record.get("chunk_total", 1),
            chunk_text=record.get("chunk_text", ""),
            similarity=100.0,
            distance=0.0,
            match=True,
            source_type=record.get("source_type", ""),
            description=record.get("description", ""),
        )

    def _collapse_to_hits(self, result: dict) -> List[DocHit]:
        if not result["ids"]:
            return []

        # One card per actual file, not per chunk — prefer each file's
        # chunk_idx==0 record as the representative row (its chunk_text
        # doubles as a natural "start of document" preview).
        by_file: Dict[str, Tuple[str, dict]] = {}
        for chunk_id, metadata in zip(result["ids"], result["metadatas"]):
            file_id = metadata.get("file_id", chunk_id)
            existing = by_file.get(file_id)
            if existing is None or metadata.get("chunk_idx", 0) < existing[1].get("chunk_idx", 0):
                by_file[file_id] = (chunk_id, metadata)

        hits = [
            DocHit(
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
                similarity=100.0,
                distance=0.0,
                match=True,
                source_type=metadata.get("source_type", ""),
                description=metadata.get("description", ""),
            )
            for chunk_id, metadata in by_file.values()
        ]
        return sorted(hits, key=lambda h: h.filename)