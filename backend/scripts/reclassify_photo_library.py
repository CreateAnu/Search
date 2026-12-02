"""reclassify_photo_library.py — one-time backfill over an *already-
indexed* photo library: classify every existing photo and move any
that looks like a picture of a document into Documents instead
(DOCUMENT_PHOTO_CLASSIFICATION_PLAN.md step 5).

Step 4 (services/document_photo_router.py, wired into
IndexingService.index_folder — see that module's own docstring) already
handles this automatically for new uploads/Drive imports/bulk local
indexing going forward, whenever SEARCH_DOC_PHOTO_CLASSIFICATION_ENABLED
is on. This script is only for photos that were indexed *before* that
wiring existed, or before that setting was turned on — a library that's
been running this feature since its first upload never needs this.

Always run with --dry-run first: it runs the exact same classify pass
and prints exactly what would move, without touching the image
catalog/vector store. Neither classification nor conversion needs
SEARCH_OCR_ENABLED to be set — both run RapidOCR directly on the raw
image (services/document_photo_classifier.py); conversion no longer
builds a synthetic PDF to run the SEARCH_OCR_ENABLED-gated OCR fallback
against (DRIVE_LABELS_SELECTION_PLAN.md Issue 6), so it reuses the
classify pass's own recognized text instead.

DocumentPhotoRouter is async (this codebase's Postgres access is async
throughout — see scripts/doc_indexer.py's own docstring for why), so
this script drives it with its own short-lived PGVectorClient +
asyncio.run(), same pattern as doc_indexer.py and load_dataset.py.

Usage:
  python scripts/reclassify_photo_library.py --dataset family_2010 --dry-run
  python scripts/reclassify_photo_library.py --dataset family_2010
"""
from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import argparse
import asyncio

from config import Config, _resolve_path
from services.catalog import RecordCatalog
from services.dataset_registry import DatasetRegistry
from services.document_photo_router import DocumentPhotoRouter
from services.drive_storage import DriveStorage, DriveStorageError
from services.embedding_providers import create_embedding_provider
from services.pg_vector_store import PGVectorClient
from utils.exceptions import NotFoundError

# Kept identical to services/media_service.py's own copy of this prefix
# (and services/indexing_service.py's / services/document_photo_router.py's)
# — duplicated rather than imported cross-module for one string constant,
# same trade-off already made elsewhere in this codebase.
_DRIVE_URI_PREFIX = "drive://"


def _run_async(coro):
    """asyncio.run(), but on Windows force SelectorEventLoop — psycopg's
    async pool (PGVectorClient below) needs loop.add_reader/add_writer,
    which the default ProactorEventLoop doesn't implement. Same fix as
    scripts/doc_indexer.py and scripts/load_dataset.py."""
    if sys.platform == "win32":
        import selectors

        return asyncio.run(coro, loop_factory=lambda: asyncio.SelectorEventLoop(selectors.SelectSelector()))
    return asyncio.run(coro)


def _build_drive_storage(config: Config) -> DriveStorage | None:
    """Mirrors scripts/load_dataset.py's own _build_drive_storage. Needed
    to read back a Drive-backed photo's bytes for classification (its
    catalog filepath is `drive://<id>`, not a local path) — an actual
    (non-dry-run) move doesn't write anything new to Drive at all any
    more (DRIVE_LABELS_SELECTION_PLAN.md Issue 6), so this is purely a
    read dependency now."""
    if not config.drive_configured:
        return None
    return DriveStorage(
        token_file=_resolve_path(config.google_oauth_token_file),
        root_folder_id=config.google_drive_root_folder_id,
    )


def _load_image_bytes(filepath: str, drive_storage: DriveStorage | None) -> bytes:
    """Mirrors services/media_service.py's MediaService._load_bytes for
    the read-the-whole-file case — duplicated rather than imported
    cross-module since that method lives on an instance built for the
    live app's request lifecycle, which this script has no equivalent
    of to hand it (same trade-off already made elsewhere in this
    codebase for the `drive://` prefix itself)."""
    if filepath.startswith(_DRIVE_URI_PREFIX):
        file_id = filepath[len(_DRIVE_URI_PREFIX):]
        if drive_storage is None:
            raise NotFoundError(f"'{filepath}' is stored in Google Drive, but Drive storage isn't configured")
        try:
            return drive_storage.download_bytes(file_id)
        except DriveStorageError as exc:
            raise NotFoundError(str(exc)) from exc
    path = Path(filepath)
    if not path.is_file():
        raise NotFoundError(f"'{filepath}' does not exist on local disk")
    return path.read_bytes()


async def _build_router(config: Config, dataset_id: str):
    pg_client = await PGVectorClient.connect(
        config.pg_dsn, min_size=config.pg_pool_min_size, max_size=config.pg_pool_max_size,
    )
    registry = DatasetRegistry(
        pg_client, config.datasets_dir,
        image_dims=config.pg_image_dims, doc_dims=config.pg_doc_dims,
    )
    context = registry.get_context(dataset_id)
    image_store = await registry.open_image_store(context)
    doc_store = await registry.open_doc_store(context)
    image_catalog = RecordCatalog(context.image_catalog_file)
    doc_catalog = RecordCatalog(context.doc_catalog_file)

    embedding_provider = create_embedding_provider(config)
    drive_storage = _build_drive_storage(config)

    router = DocumentPhotoRouter(
        dataset_id=dataset_id,
        doc_store=doc_store,
        doc_catalog=doc_catalog,
        text_embedder=embedding_provider,
        chunk_size=config.doc_chunk_size,
        chunk_overlap=config.doc_chunk_overlap,
        min_words=config.doc_photo_min_words,
        min_confidence=config.doc_photo_min_confidence,
        drive_storage=drive_storage,
    )
    return router, image_store, image_catalog, drive_storage


async def _run(config: Config, dataset_id: str, dry_run: bool) -> None:
    router, image_store, image_catalog, drive_storage = await _build_router(config, dataset_id)

    records = image_catalog.load()
    print(f"[dataset] '{dataset_id}' — {len(records)} photo record(s) to check\n")
    if dry_run:
        print("[dry-run] classification only — nothing will be moved\n")

    moved = kept_as_photo = unreadable = 0
    for file_id, record in sorted(records.items()):
        filepath = record.get("filepath", "")
        filename = record.get("filename") or Path(file_id).name
        folder_name = record.get("folder_name") or str(Path(file_id).parent)
        year = record.get("year", "")

        try:
            image_bytes = _load_image_bytes(filepath, drive_storage)
        except NotFoundError as exc:
            print(f"  ! {file_id}: {exc} — skipped")
            unreadable += 1
            continue

        result = router.classify(image_bytes)
        if result is None or not result.is_document:
            kept_as_photo += 1
            continue

        print(
            f"  -> {file_id}: looks like a document "
            f"({result.word_count} words, {result.avg_confidence:.0f}% avg confidence)"
        )
        if dry_run:
            moved += 1
            continue

        doc_record = await router.convert(
            image_bytes=image_bytes, filename=filename, folder_name=folder_name,
            year=year, source_image=record, ocr_text=result.text,
        )
        if doc_record is None:
            print("     no extractable text after chunking — left as a photo")
            kept_as_photo += 1
            continue

        await image_store.delete([file_id])
        image_catalog.remove_many([file_id])
        moved += 1

    verb = "would move" if dry_run else "moved"
    print(
        f"\n[done] {verb} {moved} photo(s) to Documents, "
        f"{kept_as_photo} left as photo(s), {unreadable} unreadable/skipped"
    )


def main() -> None:
    parser = argparse.ArgumentParser(
        description="Backfill: move already-indexed photos that look like documents into "
                     "Documents (DOCUMENT_PHOTO_CLASSIFICATION_PLAN.md step 5)"
    )
    parser.add_argument("--dataset", default=None,
                         help="Dataset id to reclassify (default from SEARCH_DEFAULT_DATASET)")
    parser.add_argument("--dry-run", action="store_true",
                         help="Classify and print what would move, without moving anything")
    args = parser.parse_args()

    config = Config.from_env()
    dataset_id = args.dataset or config.default_dataset_id
    _run_async(_run(config, dataset_id, args.dry_run))


if __name__ == "__main__":
    main()
