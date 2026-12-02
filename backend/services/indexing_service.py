"""Indexes image folders into the image vector store.

Runs from the live FastAPI app (POST /index, /index/all — see
controllers/index_controller.py) as well as from scripts/load_dataset.py.
Both call this same class so there is exactly one implementation of
"walk a folder, embed each image, upsert into Chroma" — see the module
docstring in scripts/load_dataset.py. Because the API route this backs
must not block the event loop, the (CPU/GPU-bound) embedding call is
offloaded to a worker thread via `run_in_threadpool`; the actual Chroma
calls are awaited directly since the vector store is already async.

Images are embedded and upserted in batches (AGENTS.md Sec.9 — "batch
embedding calls... not N individual single-item calls"), not one at a
time. A whole-batch embed failure falls back to embedding that batch's
files one at a time so a single corrupt image can't sink every other file
that happened to land in the same batch.
"""
from __future__ import annotations

import asyncio
import mimetypes
from pathlib import Path
from typing import TYPE_CHECKING, Optional

from fastapi.concurrency import run_in_threadpool

from services.catalog import RecordCatalog
from services.embedding_providers import ImageEmbeddingProvider
from services.text_matching import extract_year
from services.vector_store import VectorStore
from services.models import IndexStats
from utils.exceptions import ValidationError

if TYPE_CHECKING:
    from services.document_photo_router import DocumentPhotoRouter
    from services.drive_storage import DriveStorage

VALID_IMAGE_EXTENSIONS = (".jpg", ".jpeg", ".png", ".webp", ".bmp", ".tif", ".tiff")

DEFAULT_BATCH_SIZE = 64

# Kept identical to services/media_service.py's own copy of this prefix —
# duplicated rather than imported cross-module for one string constant,
# same trade-off already made elsewhere in this codebase (see
# services/drive_storage.py's DRIVE_FILE_SCOPES comment for the same
# "small enough to just keep in sync by hand" call).
_DRIVE_URI_PREFIX = "drive://"


def _batched(items: list, size: int) -> list[list]:
    return [items[i:i + size] for i in range(0, len(items), size)]


class IndexingService:
    """Indexes image folders into the image vector store."""

    def __init__(self, image_store: VectorStore, image_embedder: ImageEmbeddingProvider,
                 image_catalog: RecordCatalog, batch_size: int = DEFAULT_BATCH_SIZE,
                 document_photo_router: "DocumentPhotoRouter | None" = None):
        self._store = image_store
        self._embedder = image_embedder
        self._catalog = image_catalog
        self._batch_size = max(1, batch_size)
        # None (the default) preserves the exact pre-classification
        # behavior for every existing caller — scripts/load_dataset.py
        # constructs this class without the param at all, and even a
        # caller that does pass one only gets it when
        # config.doc_photo_classification_enabled is true (see
        # services/dataset_session.py's get_or_build) — same
        # additive-only-when-configured shape as `ocr_provider` on
        # DocIndexingService. See DOCUMENT_PHOTO_CLASSIFICATION_PLAN.md
        # step 4 and services/document_photo_router.py.
        self._document_photo_router = document_photo_router

    async def index_folder(self, folder: Path, drive_refs: dict[str, dict] | None = None) -> IndexStats:
        """`drive_refs`, when given, maps a filename in `folder` (e.g.
        "a1b2c3d4_IMG_0001.jpg") to {"file_id", "drive_url"} for a file
        already uploaded to Google Drive — see
        controllers/admin_controller.upload_images and
        scripts/load_dataset.py, the two callers that pass this. Every
        other caller (POST /index) omits it and behaves exactly as
        before: `filepath` metadata stays a real local path, and the
        file's bytes get duplicated into Postgres via raw_bytes same as
        always. When a filename IS in drive_refs, its metadata carries
        `drive://<file_id>` as `filepath` instead (so every existing
        filepath-forwarding call site — frontend, /thumb, /full — keeps
        working unchanged; see media_service.py's _load_image_bytes)
        plus `drive_url`, and raw_bytes is skipped for it, since Drive is
        now that file's byte-level store and duplicating it into Postgres
        too would mean paying to store every uploaded photo twice. A file
        with no entry in drive_refs (upload to Drive failed, or Drive
        isn't configured) degrades gracefully to the local-path behavior
        for just that one file."""
        if not folder.is_dir():
            raise ValidationError(f"folder not found: {folder}")

        folder_name = folder.name
        year = extract_year(folder_name)

        candidates = self._list_candidates(folder)
        if not candidates:
            return IndexStats(folder=folder_name, added=0, skipped=0, failed=0)

        file_ids = [f"{folder_name}/{entry.name}" for entry in candidates]
        # One batched existence check instead of one `get` per file.
        # include=["metadatas"] (not just ids) so the healing pass just
        # below can catalog anything that's already in the store but
        # missing from the catalog, without a second round-trip.
        existing = await self._store.get(ids=file_ids, include=["metadatas"])
        already_indexed = set(existing["ids"])

        to_index = [(entry, file_id) for entry, file_id in zip(candidates, file_ids)
                    if file_id not in already_indexed]
        skipped = len(candidates) - len(to_index)

        # Document-photo auto-classification (DOCUMENT_PHOTO_CLASSIFICATION_PLAN.md
        # step 4) — a no-op loop when self._document_photo_router is None
        # (classification not configured), same as every OCR-fallback
        # check elsewhere in this codebase being a no-op when
        # ocr_provider is None. Runs once here, before the embed-batching
        # loop below, rather than per-batch: a routed file must never
        # reach that loop at all (it doesn't get embedded as an image,
        # doesn't count toward `added`), and doing this as a filter over
        # `to_index` up front — rather than an `if` inside the batching
        # loop — keeps that loop exactly as it was for every other
        # caller/dataset that hasn't turned this on.
        routed_to_documents = 0
        if self._document_photo_router is not None and to_index:
            still_images: list[tuple[Path, str]] = []
            for entry, file_id in to_index:
                try:
                    image_bytes = entry.read_bytes()
                except OSError:
                    # Unreadable now (permissions, file moved mid-run) —
                    # leave it in the image pipeline; the existing
                    # per-file embedding try/except below already turns
                    # this into a normal `failed` count instead of a
                    # classification-specific one.
                    still_images.append((entry, file_id))
                    continue

                result = self._document_photo_router.classify(image_bytes)
                if result is None or not result.is_document:
                    still_images.append((entry, file_id))
                    continue

                drive_ref = (drive_refs or {}).get(entry.name)
                source_image = {
                    "filepath": f"drive://{drive_ref['file_id']}" if drive_ref else str(entry),
                    "filename": entry.name,
                    "folder_name": folder_name,
                    "year": year,
                    "modality": "image",
                    **({"drive_url": drive_ref["drive_url"]} if drive_ref else {}),
                }
                doc_record = await self._document_photo_router.convert(
                    image_bytes=image_bytes, filename=entry.name, folder_name=folder_name,
                    year=year, source_image=source_image, ocr_text=result.text,
                )
                if doc_record is None:
                    # No extractable text — most commonly OCR isn't
                    # configured (see DocumentPhotoRouter.convert's
                    # docstring). Falls back to indexing this file as an
                    # ordinary photo rather than silently dropping it.
                    still_images.append((entry, file_id))
                    continue
                routed_to_documents += 1
            to_index = still_images

        added = failed = 0
        catalog_records: dict[str, dict] = {}

        # Self-heal: a file can already be in the vector store (so it's
        # fully searchable) while missing from the catalog (so it's
        # invisible as an album) if a previous run hit the bug fixed
        # below — the catalog used to be written once, at the very end of
        # this whole method, so a later batch's store-write failing
        # discarded every earlier batch's catalog entries too, and this
        # dedup check then skips those same ids as "already indexed" on
        # every retry after that, forever, since the fix can't run again
        # for files it thinks are already done. Backfill any such orphans
        # here so a plain re-run of index_folder repairs old damage
        # instead of only preventing new damage.
        already_cataloged = set(self._catalog.load().keys())
        orphaned = {
            file_id: metadata
            for file_id, metadata in zip(existing["ids"], existing["metadatas"])
            if file_id not in already_cataloged and metadata.get("folder_name")
        }
        self._catalog.upsert_many(orphaned)

        for batch in _batched(to_index, self._batch_size):
            paths = [str(entry) for entry, _ in batch]
            try:
                embeddings = await run_in_threadpool(self._embedder.embed_image_files, paths)
            except Exception:
                # Whole-batch embedding failed — retry this batch one file
                # at a time so a single corrupt image doesn't fail every
                # other file that happened to share its batch.
                embeddings = []
                for entry, _ in batch:
                    try:
                        embeddings.append(await run_in_threadpool(self._embedder.embed_image_file, str(entry)))
                    except Exception:
                        embeddings.append(None)

            ids, good_embeddings, metadatas, raw_bytes = [], [], [], []
            for (entry, file_id), embedding in zip(batch, embeddings):
                if embedding is None:
                    failed += 1
                    continue
                drive_ref = (drive_refs or {}).get(entry.name)
                metadata = {
                    "filepath": f"drive://{drive_ref['file_id']}" if drive_ref else str(entry),
                    "filename": entry.name,
                    "folder_name": folder_name,
                    "year": year,
                    "modality": "image",
                }
                if drive_ref:
                    metadata["drive_url"] = drive_ref["drive_url"]
                ids.append(file_id)
                good_embeddings.append(embedding)
                metadatas.append(metadata)
                catalog_records[file_id] = metadata
                if drive_ref:
                    # Drive is this file's byte-level store now — see the
                    # docstring above. Don't also copy it into Postgres.
                    raw_bytes.append(None)
                else:
                    # Store the original file's bytes in the same row as its
                    # embedding/metadata, not just on disk at `filepath` — see
                    # PGVectorStore.upsert()'s `raw_bytes` param. Best-effort:
                    # the embedding already succeeded above, so a rare read
                    # failure here (permissions, file moved mid-run) shouldn't
                    # sink an otherwise-good record — it just won't have its
                    # bytes duplicated into Postgres this run.
                    try:
                        content_type = mimetypes.guess_type(entry.name)[0]
                        raw_bytes.append((entry.read_bytes(), content_type))
                    except OSError:
                        raw_bytes.append(None)

            if ids:
                try:
                    await self._store.upsert(
                        ids=ids, embeddings=good_embeddings, metadatas=metadatas, raw_bytes=raw_bytes,
                    )
                except Exception:
                    # This used to be unguarded, unlike the embedding call
                    # above — a single bad batch (e.g. a dropped Postgres
                    # connection mid-upload, which happens on a serverless
                    # DB that's gone idle) aborted index_folder entirely,
                    # discarding every earlier batch's catalog_records even
                    # though those batches' store writes had already
                    # committed and were now permanently searchable. Now:
                    # only this batch is marked failed; earlier batches are
                    # already cataloged (see below) and later batches still
                    # get a chance to run.
                    failed += len(ids)
                    continue
                added += len(ids)
                # Catalog (services/catalog.py) updated right after *this*
                # batch's store write succeeds, not once at the very end of
                # the whole folder — so a later batch failing can never
                # erase an earlier batch's already-successful catalog
                # entry, and EventMatcher/AlbumService see each batch's new
                # files as soon as that batch lands, not only once the
                # entire upload finishes.
                for file_id, metadata in zip(ids, metadatas):
                    catalog_records[file_id] = metadata
                self._catalog.upsert_many({file_id: catalog_records[file_id] for file_id in ids})

        return IndexStats(
            folder=folder_name, added=added, skipped=skipped, failed=failed,
            routed_to_documents=routed_to_documents,
        )

    async def index_all_subfolders(self, root: Path) -> list[IndexStats]:
        if not root.is_dir():
            raise ValidationError(f"root not found: {root}")
        return [
            await self.index_folder(entry)
            for entry in sorted(root.iterdir()) if entry.is_dir()
        ]

    @staticmethod
    def _list_candidates(folder: Path) -> list[Path]:
        return [
            entry for entry in sorted(folder.iterdir())
            if entry.is_file() and entry.suffix.lower() in VALID_IMAGE_EXTENSIONS
        ]

    async def find_new_files(self, folder: Path) -> list[Path]:
        """Files in `folder` not yet indexed — the same existence check
        index_folder does internally, exposed so a caller can upload
        exactly these to Drive *before* calling index_folder, without
        duplicating the dedup logic (drift risk) or re-uploading files
        that are already indexed on a re-run. See scripts/load_dataset.py."""
        if not folder.is_dir():
            raise ValidationError(f"folder not found: {folder}")
        candidates = self._list_candidates(folder)
        if not candidates:
            return []
        folder_name = folder.name
        file_ids = [f"{folder_name}/{entry.name}" for entry in candidates]
        existing = await self._store.get(ids=file_ids, include=[])
        already_indexed = set(existing["ids"])
        return [entry for entry, file_id in zip(candidates, file_ids) if file_id not in already_indexed]

    async def cleanup_stale_records(self) -> dict:
        """Delete records indexed without a folder_name (pre-migration data).

        Never touches the catalog: catalog entries are only ever written
        by `index_folder` above, which always sets folder_name, so a
        pre-migration stale record (no folder_name) was never in the
        catalog to begin with.
        """
        all_data = await self._store.get(include=["metadatas"])
        stale_ids = [
            file_id
            for file_id, metadata in zip(all_data["ids"], all_data["metadatas"])
            if not metadata.get("folder_name")
        ]
        if stale_ids:
            await self._store.delete(stale_ids)
        return {"deleted": len(stale_ids), "remaining": await self._store.count()}

    async def sync_with_drive(self, drive: "DriveStorage", *, folder_name: Optional[str] = None) -> dict:
        """Reconciles this dataset's Drive-backed image records against
        Drive's own current state. A file deleted (or moved to Trash)
        directly in Drive, outside this app, otherwise stays indexed
        forever — still searchable, still shown in its album — with every
        thumbnail/full-image request for it 404ing the moment anyone
        actually tries to view it, which is what shows up on the frontend
        as an album full of empty/broken cards. This is the fix: drop
        those records from both the vector store and the catalog (see
        services/catalog.py) so albums/search reflect Drive as it is now.

        Deliberately one-directional — only ever removes records, never
        re-adds a file that reappeared in Drive (undeleting isn't
        something this app should act on unprompted; re-running
        POST /admin/upload/images does that). Scoped to `folder_name` when
        given (one album), otherwise every drive://-backed record in this
        dataset. Local-filesystem-backed records (a filepath without the
        drive:// prefix) are untouched — there's nothing on Drive to check
        them against.
        """
        where = {"folder_name": folder_name} if folder_name else None
        result = await self._store.get(where=where, include=["metadatas"])

        drive_backed = [
            (file_id, metadata)
            for file_id, metadata in zip(result["ids"], result["metadatas"])
            if metadata.get("filepath", "").startswith(_DRIVE_URI_PREFIX)
        ]
        if not drive_backed:
            return {"checked": 0, "removed": 0, "removed_files": []}

        # One Drive API round trip per file — a handful of concurrent
        # in-flight checks keeps a large album from taking one-request-at-
        # a-time forever. Capped, not unbounded: DriveStorage._request
        # already retries a real rate-limit response, but there's no
        # reason to invite more of them than necessary by firing every
        # check at once.
        semaphore = asyncio.Semaphore(8)

        async def _check(file_id: str, metadata: dict) -> tuple[str, dict, bool]:
            drive_file_id = metadata["filepath"][len(_DRIVE_URI_PREFIX):]
            async with semaphore:
                still_there = await run_in_threadpool(drive.get_file_metadata, drive_file_id)
            return file_id, metadata, still_there is None

        checked = await asyncio.gather(*(_check(file_id, metadata) for file_id, metadata in drive_backed))

        stale_ids = [file_id for file_id, _metadata, is_stale in checked if is_stale]
        removed_files = [
            {"file_id": file_id, "filename": metadata.get("filename", file_id)}
            for file_id, metadata, is_stale in checked if is_stale
        ]

        if stale_ids:
            await self._store.delete(stale_ids)
            self._catalog.remove_many(stale_ids)

        return {"checked": len(drive_backed), "removed": len(stale_ids), "removed_files": removed_files}
