"""doc_indexer.py — PDF / DOCX / TXT / MD text-chunk indexer.

Walks event folders, extracts text from each supported document, splits
it into overlapping chunks, embeds each chunk with the Nomic text model
(document-side prefix, not the query-side one used by search), and stores
the vectors in the doc vector store for `DocSearchService` / POST
/search/doc to query later.

All business logic lives in `services/doc_indexing_service.py`; this
script only parses CLI arguments, builds the dependency graph, and prints
progress.

DocIndexingService is the same class the live FastAPI app's POST
/index/doc route uses, and that class is async because the app talks to
Postgres via an AsyncConnectionPool (AGENTS.md Sec.1/Sec.4) — so this
script drives it with its own short-lived PGVectorClient +
asyncio.run(), same pattern as scripts/load_dataset.py's image-indexing
step.

Usage:
  python scripts/doc_indexer.py --all    "/path/to/Dataset"
  python scripts/doc_indexer.py --folder "/path/to/Dataset/Board Minutes 2011"
  python scripts/doc_indexer.py --all    "..." --dataset family_2010
"""
from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import argparse
import asyncio

from config import Config
from services.catalog import RecordCatalog
from services.dataset_registry import DatasetRegistry
from services.doc_indexing_service import DocIndexingService
from services.embedding_providers import create_embedding_provider
from services.ocr_provider import create_ocr_provider
from services.pg_vector_store import PGVectorClient


def _run_async(coro):
    """asyncio.run(), but on Windows force SelectorEventLoop — psycopg's
    async pool (PGVectorClient below) needs loop.add_reader/add_writer,
    which the default ProactorEventLoop doesn't implement. Same fix as
    scripts/load_dataset.py and server.py."""
    if sys.platform == "win32":
        import selectors

        return asyncio.run(coro, loop_factory=lambda: asyncio.SelectorEventLoop(selectors.SelectSelector()))
    return asyncio.run(coro)


async def _build_indexing_service(config: Config, dataset_id: str):
    pg_client = await PGVectorClient.connect(
        config.pg_dsn, min_size=config.pg_pool_min_size, max_size=config.pg_pool_max_size,
    )
    registry = DatasetRegistry(
        pg_client, config.datasets_dir,
        image_dims=config.pg_image_dims, doc_dims=config.pg_doc_dims,
    )
    context = registry.get_context(dataset_id)
    doc_store = await registry.open_doc_store(context)
    doc_catalog = RecordCatalog(context.doc_catalog_file)

    embedding_provider = create_embedding_provider(config)
    ocr_provider = create_ocr_provider(config)  # None unless SEARCH_OCR_ENABLED=true

    service = DocIndexingService(
        doc_store, embedding_provider, doc_catalog,
        config.doc_chunk_size, config.doc_chunk_overlap, batch_size=config.ingest_batch_size,
        ocr_provider=ocr_provider, ocr_min_chars_per_page=config.ocr_min_chars_per_page,
    )
    return service, doc_store


def _print_folder_stats(stats) -> None:
    print(f"  -> {stats.folder}: +{stats.added} added, {stats.skipped} skipped, {stats.failed} failed")


async def _run(config: Config, dataset_id: str, args) -> None:
    service, doc_store = await _build_indexing_service(config, dataset_id)
    print(f"[dataset] '{dataset_id}'  —  {await doc_store.count()} doc chunk records\n")

    if args.all and Path(args.all).is_dir():
        root = Path(args.all)
        print(f"[startup] root: {root}\n")
        results = await service.index_all_subfolders(root)
        for stats in results:
            _print_folder_stats(stats)

        total_added = sum(r.added for r in results)
        print(f"\n[done] {total_added} documents indexed")
        print(f"[dataset] '{dataset_id}': {await doc_store.count()} total doc chunk records")

    elif args.folder and Path(args.folder).is_dir():
        stats = await service.index_folder(Path(args.folder))
        _print_folder_stats(stats)
        print(f"[dataset] '{dataset_id}': {await doc_store.count()} total doc chunk records")

    else:
        print("[doc_indexer] nothing to do — pass --all or --folder")


def main() -> None:
    parser = argparse.ArgumentParser(description="PDF/DOCX/TXT/MD document chunk indexer")
    parser.add_argument("--dataset", default=None, help="Dataset id to index into (default from SEARCH_DEFAULT_DATASET)")
    parser.add_argument("--folder", default="", help="Index a single event folder")
    parser.add_argument("--all", default="", help="Index all subfolders of a root Dataset folder")
    args = parser.parse_args()

    config = Config.from_env()
    dataset_id = args.dataset or config.default_dataset_id
    _run_async(_run(config, dataset_id, args))


if __name__ == "__main__":
    main()
