"""calibrate_threshold.py — measure real distance stats to (re)calibrate
SEARCH_IMAGE_THRESHOLD for the Nomic embeddings now in use.

All the actual math lives in `services/threshold_calibration.py`; this
script only wires up the dataset/model dependencies, runs it, and prints
a human-readable summary.

Usage:
  # quick proxy, zero setup — just needs an indexed dataset
  python scripts/calibrate_threshold.py

  # see indexed file_ids grouped by folder, to help you write queries.json
  python scripts/calibrate_threshold.py --list-ids

  # the real thing: text -> image ground truth
  python scripts/calibrate_threshold.py --queries queries.json

  python scripts/calibrate_threshold.py --dataset myset --queries queries.json --negatives-per-query 300

queries.json format:
  {
    "birthday cake": ["founders_day_2019/IMG_042.jpg", "founders_day_2019/IMG_051.jpg"],
    "people shaking hands": ["awards_2021/IMG_118.jpg"]
  }
  file_ids are "{folder_name}/{filename}" — exactly what --list-ids prints,
  and what IndexingService stores as the id for every image.
"""
from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import argparse
import json
from collections import defaultdict


from config import Config
from services.sync_pg_vector_store import SyncPGVectorClient
from services.sync_dataset_registry import DatasetRegistry
from services.embedding_providers import create_embedding_provider
from services.threshold_calibration import (
    DistanceStats, image_to_image_stats, suggest_threshold, text_to_image_stats,
)


def _print_stats(stats: "DistanceStats | None") -> None:
    if stats is None:
        print("    (no data)")
        return
    print(
        f"    n={stats.count:<6} p5={stats.p5:.3f}  p25={stats.p25:.3f}  "
        f"p50={stats.p50:.3f}  p75={stats.p75:.3f}  p95={stats.p95:.3f}  "
        f"min={stats.min:.3f}  max={stats.max:.3f}"
    )


def _list_ids(image_store) -> None:
    data = image_store.get_all_with_embeddings()
    by_folder = defaultdict(list)
    for file_id, metadata in zip(data["ids"], data["metadatas"]):
        by_folder[metadata.get("folder_name", "?")].append(file_id)
    for folder in sorted(by_folder):
        ids = by_folder[folder]
        print(f"\n{folder}  ({len(ids)} images)")
        for file_id in ids[:5]:
            print(f"    {file_id}")
        if len(ids) > 5:
            print(f"    ... and {len(ids) - 5} more")


def main() -> None:
    parser = argparse.ArgumentParser(description="Measure distance stats to calibrate SEARCH_IMAGE_THRESHOLD")
    parser.add_argument("--dataset", default=None, help="Dataset id (default from SEARCH_DEFAULT_DATASET)")
    parser.add_argument("--queries", default=None, help="Path to a JSON file of {query text: [expected file_ids]}")
    parser.add_argument("--negatives-per-query", type=int, default=200)
    parser.add_argument("--seed", type=int, default=0)
    parser.add_argument("--list-ids", action="store_true",
                         help="Print indexed file_ids grouped by folder (to help write --queries), then exit")
    parser.add_argument("--skip-image-proxy", action="store_true",
                         help="Skip the free same/different-folder proxy stats")
    args = parser.parse_args()

    config = Config.from_env()
    dataset_id = args.dataset or config.default_dataset_id

    pg_client = SyncPGVectorClient.connect(
        config.pg_dsn, min_size=config.pg_pool_min_size, max_size=config.pg_pool_max_size,
    )
    registry = DatasetRegistry(
        pg_client, config.datasets_dir,
        image_dims=config.pg_image_dims, doc_dims=config.pg_doc_dims,
    )
    context = registry.get_context(dataset_id)
    image_store = registry.open_image_store(context)

    print(f"[dataset] '{dataset_id}'  —  {image_store.count()} indexed images\n")

    if image_store.count() == 0:
        print("[calibrate] image collection is empty — index a folder first")
        return

    if args.list_ids:
        _list_ids(image_store)
        return

    if not args.skip_image_proxy:
        print("── image-to-image proxy (same-folder vs. different-folder) ──")
        proxy_pos, proxy_neg = image_to_image_stats(image_store.get_all_with_embeddings(), seed=args.seed)
        print("  same-folder (proxy positives):")
        _print_stats(proxy_pos)
        print("  different-folder (proxy negatives):")
        _print_stats(proxy_neg)
        print("  NOTE: this never touches text embeddings, and folder-mates aren't")
        print("  guaranteed to look alike — a sanity check, not a threshold source.\n")

    if not args.queries:
        print("For a real threshold, pass --queries path/to/queries.json")
        print('  Format: {"query text": ["folder_name/filename.jpg", ...], ...}')
        print("  Run with --list-ids to see available file_ids grouped by folder.")
        return

    queries_path = Path(args.queries)
    if not queries_path.exists():
        print(f"[calibrate] queries file not found: {queries_path}")
        return
    labeled_queries = json.loads(queries_path.read_text())
    if not labeled_queries:
        print("[calibrate] queries file is empty")
        return

    print(f"── text-to-image (real) — {len(labeled_queries)} labeled queries ──")
    print("[calibrate] loading Nomic model (first run downloads weights)...")
    embedding_provider = create_embedding_provider(config)

    positives, negatives = text_to_image_stats(
        image_store.get_all_with_embeddings(), embedding_provider, labeled_queries,
        negatives_per_query=args.negatives_per_query, seed=args.seed,
    )
    print("  true positives (query -> expected match):")
    _print_stats(positives)
    print("  true negatives (query -> random other image):")
    _print_stats(negatives)

    threshold = suggest_threshold(positives, negatives)
    print()
    if threshold is None:
        print("[calibrate] positives and negatives overlap too much for a clean cutoff.")
        print("            Add more / more varied labeled queries and try again.")
    else:
        print(f"[calibrate] suggested SEARCH_IMAGE_THRESHOLD ~= {threshold}")
        print(f"            (midpoint of positives p95={positives.p95:.3f} and negatives p5={negatives.p5:.3f})")
        print("            Set this in backend/.env, then sanity-check against real searches.")


if __name__ == "__main__":
    main()
