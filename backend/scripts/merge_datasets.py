"""merge_datasets.py — combine datasets into a new one without re-embedding.

Copies every image/doc vector already stored for each source dataset
into a brand-new target dataset. Source ids are namespaced by their
source dataset id, so two datasets that happen to share folder/file
names never collide. No embedding model is loaded or called — this only
moves vectors that already exist between collections.

Usage:
  python scripts/merge_datasets.py --sources family_2010 family_2011 --target family_merged
  python scripts/merge_datasets.py --sources trip_a trip_b trip_c --target all_trips
"""
from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import argparse


from config import Config
from services.sync_pg_vector_store import SyncPGVectorClient
from services.sync_dataset_registry import DatasetRegistry


def main() -> None:
    parser = argparse.ArgumentParser(description="Merge datasets by copying existing vectors")
    parser.add_argument("--sources", nargs="+", required=True, help="Two or more source dataset ids")
    parser.add_argument("--target", required=True, help="New dataset id to create from the merge")
    args = parser.parse_args()

    config = Config.from_env()
    pg_client = SyncPGVectorClient.connect(
        config.pg_dsn, min_size=config.pg_pool_min_size, max_size=config.pg_pool_max_size,
    )
    registry = DatasetRegistry(
        pg_client, config.datasets_dir,
        image_dims=config.pg_image_dims, doc_dims=config.pg_doc_dims,
    )

    print(f"[merge] {args.sources} → '{args.target}' ...")
    stats = registry.merge(args.sources, args.target)

    print(f"\n{'─' * 52}")
    print(f"  target dataset      : {stats.target_dataset_id}")
    print(f"  sources             : {', '.join(stats.source_dataset_ids)}")
    print(f"  images copied       : {stats.images_copied}")
    print(f"  docs copied         : {stats.docs_copied}")
    print(f"{'─' * 52}\n")


if __name__ == "__main__":
    main()
