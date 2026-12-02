"""load_dataset.py — one-command initial load for a dataset.

Runs Nomic image indexing (embeds photos -> image vector store). This is
pure orchestration — it just calls the same IndexingService the live
image-indexing route already uses, so there is exactly one
implementation of this step. Re-running it on a dataset you've already
loaded is safe and cheap: it skips files it's already embedded, so
nothing gets re-embedded.

This script only handles the *initial load* of one dataset. Combining
two already-loaded datasets into a third is a different operation —
use `merge_datasets.py` for that.

IndexingService is the same class the live FastAPI app's POST /index
route uses, and that class is async because the app talks to Postgres
via an AsyncConnectionPool (AGENTS.md Sec.1/Sec.4) — so this script
drives it with its own short-lived PGVectorClient + asyncio.run().

Usage (run from the backend/ root, or anywhere — this bootstraps its
own path):
  python scripts/load_dataset.py --dataset family_2010 --all "D:\\Family2010"
  python scripts/load_dataset.py --dataset trip_japan --folder "D:\\Trips\\Japan 2024"
"""
from __future__ import annotations

import sys
from pathlib import Path

# Scripts live one level below the backend root, so the root (where
# config.py, models.py, services/, utils/ live) needs to be on sys.path
# whether this is run as `python scripts/load_dataset.py` or
# `python -m scripts.load_dataset`.
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import argparse
import asyncio
import mimetypes

from fastapi.concurrency import run_in_threadpool

from config import Config, _resolve_path
from services.catalog import RecordCatalog
from services.dataset_registry import DatasetRegistry
from services.drive_storage import DriveStorage, DriveStorageError
from services.embedding_providers import create_embedding_provider
from services.indexing_service import IndexingService
from services.pg_vector_store import PGVectorClient


def _run_async(coro):
    """asyncio.run(), but on Windows force SelectorEventLoop instead of the
    default ProactorEventLoop — psycopg's async pool needs
    loop.add_reader/add_writer on the Postgres socket, which
    ProactorEventLoop doesn't implement. Same fix server.py already uses
    for the live app, via loop_factory (not the older
    asyncio.set_event_loop_policy(WindowsSelectorEventLoopPolicy()), which
    psycopg's own error message no longer recommends and which is
    deprecated as of Python 3.14 anyway).
    """
    if sys.platform == "win32":
        import selectors

        return asyncio.run(coro, loop_factory=lambda: asyncio.SelectorEventLoop(selectors.SelectSelector()))
    return asyncio.run(coro)


def _make_registry_kwargs(config: Config) -> dict:
    return dict(image_dims=config.pg_image_dims, doc_dims=config.pg_doc_dims)


def _build_drive_storage(config: Config) -> DriveStorage | None:
    """Same GOOGLE_OAUTH_TOKEN_FILE/GOOGLE_DRIVE_ROOT_FOLDER_ID config as
    the live app (see app.py's lifespan) — None (and pure local-path
    behavior, unchanged from before Drive support existed) if either
    isn't set, so this script works the same as always for anyone not
    using Drive."""
    if not config.drive_configured:
        return None
    return DriveStorage(
        token_file=_resolve_path(config.google_oauth_token_file),
        root_folder_id=config.google_drive_root_folder_id,
    )


async def _upload_new_files_to_drive(
    indexing_service: IndexingService, drive_storage: DriveStorage, dataset_id: str, folder: Path,
) -> dict[str, dict]:
    """Uploads only files index_folder would actually add (skips anything
    already indexed, so re-running this script never re-uploads or
    duplicates a file in Drive). A per-file upload failure (after
    drive_storage's own retries — see services/drive_storage.py) is
    logged and that one file falls back to local-path storage for this
    run rather than aborting the whole folder."""
    new_files = await indexing_service.find_new_files(folder)
    if not new_files:
        return {}

    drive_refs: dict[str, dict] = {}
    print(f"  uploading {len(new_files)} new file(s) to Drive ({dataset_id}/{folder.name})...")
    for i, entry in enumerate(new_files, 1):
        try:
            content = entry.read_bytes()
            content_type = mimetypes.guess_type(entry.name)[0]
            result = await run_in_threadpool(
                drive_storage.upload_bytes, content, entry.name, dataset_id, folder.name,
            )
            drive_refs[entry.name] = result
        except (DriveStorageError, OSError) as exc:
            print(f"    [drive] upload failed for '{entry.name}', will index with a local path instead: {exc}")
        if i % 25 == 0 or i == len(new_files):
            print(f"    {i}/{len(new_files)} uploaded")
    return drive_refs


async def _index_images(config: Config, dataset_id: str, root: str, folder: str):
    """Async, via the same IndexingService the live API uses."""
    pg_client = await PGVectorClient.connect(
        config.pg_dsn, min_size=config.pg_pool_min_size, max_size=config.pg_pool_max_size,
    )
    registry = DatasetRegistry(pg_client, config.datasets_dir, **_make_registry_kwargs(config))
    context = registry.get_context(dataset_id)
    image_store = await registry.open_image_store(context)
    image_catalog = RecordCatalog(context.image_catalog_file)

    embedding_provider = create_embedding_provider(config)
    indexing_service = IndexingService(
        image_store, embedding_provider, image_catalog, batch_size=config.ingest_batch_size
    )

    drive_storage = _build_drive_storage(config)
    if drive_storage is None:
        print("  [drive] GOOGLE_OAUTH_TOKEN_FILE/GOOGLE_DRIVE_ROOT_FOLDER_ID not set — "
              "indexing with local paths only, same as always.")

    async def _index_one(folder_path: Path):
        drive_refs = None
        if drive_storage is not None:
            drive_refs = await _upload_new_files_to_drive(
                indexing_service, drive_storage, dataset_id, folder_path,
            )
        return await indexing_service.index_folder(folder_path, drive_refs=drive_refs)

    if root:
        results = [await _index_one(entry) for entry in sorted(Path(root).iterdir()) if entry.is_dir()]
    else:
        results = [await _index_one(Path(folder))]

    total = await image_store.count()
    return results, total


def load_dataset(
    config: Config,
    dataset_id: str,
    root: str = "",
    folder: str = "",
) -> None:
    print(f"[dataset] '{dataset_id}'  (./{config.datasets_dir}/{dataset_id})\n")

    print("── image indexing (Nomic) ─────────────────────────────────────")
    image_results, image_total = _run_async(_index_images(config, dataset_id, root, folder))
    for stats in image_results:
        print(f"  {stats.folder}: +{stats.added} added, {stats.skipped} skipped, {stats.failed} failed")
    print(f"  -> {image_total} total images in '{dataset_id}'\n")

    print(f"[load_dataset] '{dataset_id}' ready — {image_total} images.")
    print(f"  Start the server against it with: python server.py --dataset {dataset_id}")


def main() -> None:
    parser = argparse.ArgumentParser(description="One-command initial load for a dataset")
    parser.add_argument("--dataset", required=True, help="Dataset id to load into (created if new)")
    source = parser.add_mutually_exclusive_group(required=True)
    source.add_argument("--all", default="", help="Root folder whose subfolders are each an event")
    source.add_argument("--folder", default="", help="A single event folder")
    args = parser.parse_args()

    source_path = Path(args.all or args.folder)
    if not source_path.is_dir():
        parser.error(f"not a directory: {source_path}")

    config = Config.from_env()
    load_dataset(config, args.dataset, root=args.all, folder=args.folder)


if __name__ == "__main__":
    main()
