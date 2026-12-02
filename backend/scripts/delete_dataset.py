"""delete_dataset.py — permanently remove a dataset.

Deletes the two vector-store collections (images/docs) for a dataset,
plus its side folder — catalog files and manifest.json. There is no
recycle bin: once this runs `--live`, the data is gone and would need to
be re-indexed from the original photos to come back.

Handy for cleaning up a dataset created by mistake — e.g. a typo'd
source id that got silently auto-registered as an empty dataset by an
older build of merge_datasets.py.

Defaults to a dry run that only reports what's there; pass --live to
actually delete, and you'll be asked to type the dataset id back to
confirm.

Usage:
  python scripts/delete_dataset.py --dataset family_2010_typo
  python scripts/delete_dataset.py --dataset family_2010_typo --live
"""
from __future__ import annotations

import sys
from pathlib import Path

# Scripts live one level below the backend root, so the root (where
# config.py, models.py, services/, utils/ live) needs to be on sys.path
# whether this is run as `python scripts/delete_dataset.py` or
# `python -m scripts.delete_dataset`.
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import argparse


from config import Config
from services.sync_pg_vector_store import SyncPGVectorClient
from services.sync_dataset_registry import DatasetRegistry


def main() -> None:
    parser = argparse.ArgumentParser(description="Permanently delete a dataset")
    parser.add_argument("--dataset", required=True, help="Dataset id to delete")
    parser.add_argument(
        "--live", action="store_true",
        help="Actually delete. Without this flag, only reports what would be removed.",
    )
    args = parser.parse_args()

    config = Config.from_env()
    pg_client = SyncPGVectorClient.connect(
        config.pg_dsn, min_size=config.pg_pool_min_size, max_size=config.pg_pool_max_size,
    )
    registry = DatasetRegistry(
        pg_client, config.datasets_dir,
        image_dims=config.pg_image_dims, doc_dims=config.pg_doc_dims,
    )

    if not registry.dataset_exists(args.dataset):
        print(f"[delete] '{args.dataset}' does not exist — nothing to do.")
        return

    context = registry.get_context(args.dataset)
    image_count = registry.open_image_store(context).count()
    doc_count = registry.open_doc_store(context).count()

    print(f"[delete] '{args.dataset}': {image_count} images, {doc_count} docs,")
    print(f"         plus catalog files and manifest.json")

    if args.dataset == config.default_dataset_id:
        print(f"\n  ⚠ '{args.dataset}' is SEARCH_DEFAULT_DATASET in your .env — the server\n"
              f"    will silently re-create it as a fresh, empty dataset next time it starts\n"
              f"    unless you also update that setting.")

    if not args.live:
        print("\n[delete] dry run — nothing deleted. Re-run with --live to actually delete.")
        return

    confirm = input(f"\nType the dataset id ('{args.dataset}') to confirm permanent deletion: ")
    if confirm.strip() != args.dataset:
        print("[delete] confirmation did not match — aborted, nothing deleted.")
        return

    stats = registry.delete(args.dataset)
    print(f"\n[delete] done — removed '{stats.dataset_id}' "
          f"({stats.image_count} images, {stats.doc_count} docs).")


if __name__ == "__main__":
    main()
