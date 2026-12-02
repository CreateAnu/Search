"""face_indexer.py — InsightFace face detection + ArcFace embedding indexer.

Walks event folders, detects faces, crops thumbnails, and stores 512-dim
ArcFace embeddings in the face vector store for later clustering and
person search by server.py.

NOTE: the buffalo_l model (~500MB) downloads automatically on first run
      and needs internet access once. It is cached at ~/.insightface/models/

All business logic lives in `services/face_services.py`; this script
only parses CLI arguments, builds the dependency graph, and prints
progress.

Usage:
  python scripts/face_indexer.py --all    "/path/to/Dataset"
  python scripts/face_indexer.py --folder "/path/to/Dataset/Founders Day 2011"
  python scripts/face_indexer.py --all    "..." --dry-run
  python scripts/face_indexer.py --all    "..." --reset-state
"""
from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import argparse


from config import Config
from services.sync_pg_vector_store import SyncPGVectorClient
from services.sync_dataset_registry import DatasetRegistry
from services.face_detection import FaceCropWriter, InsightFaceDetector
from services.face_index_state import FaceIndexStateRepository
from services.face_services import FaceIndexingService
from services.sync_vector_store import VectorStore


def build_indexing_service(config: Config, dataset_id: str) -> tuple[FaceIndexingService, VectorStore]:
    pg_client = SyncPGVectorClient.connect(
        config.pg_dsn, min_size=config.pg_pool_min_size, max_size=config.pg_pool_max_size,
    )
    registry = DatasetRegistry(
        pg_client, config.datasets_dir,
        image_dims=config.pg_image_dims, face_dims=config.pg_face_dims, doc_dims=config.pg_doc_dims,
    )
    context = registry.get_context(dataset_id)
    face_store = registry.open_face_store(context)

    detector = InsightFaceDetector(
        model_name=config.insightface_model_name,
        providers=config.insightface_providers,
        det_width=config.insightface_det_width,
        det_height=config.insightface_det_height,
        min_score=config.min_face_detection_score,
    )
    crop_writer = FaceCropWriter(output_dir=context.face_crops_dir, padding=config.face_crop_padding)
    state_repository = FaceIndexStateRepository(context.face_index_state_file)

    service = FaceIndexingService(face_store, detector, crop_writer, state_repository)
    return service, face_store


def _print_folder_stats(stats, dry_run: bool) -> None:
    prefix = "[dry-run] " if dry_run else ""
    print(f"  {prefix}→ {stats.folder}: {stats.faces} faces / {stats.images} images "
          f"(skipped {stats.skipped}, no-face {stats.no_face}, failed {stats.failed})")


def main() -> None:
    parser = argparse.ArgumentParser(description="InsightFace face detection indexer")
    parser.add_argument("--dataset", default=None, help="Dataset id to index into (default from SEARCH_DEFAULT_DATASET)")
    parser.add_argument("--folder", default="", help="Index a single event folder")
    parser.add_argument("--all", default="", help="Index all subfolders of a root Dataset folder")
    parser.add_argument("--dry-run", action="store_true", help="Detect + count faces, don't write to DB")
    parser.add_argument("--reset-state", action="store_true", help="Ignore state file, re-process everything")
    args = parser.parse_args()

    config = Config.from_env()
    dataset_id = args.dataset or config.default_dataset_id
    service, face_store = build_indexing_service(config, dataset_id)
    print(f"[dataset] '{dataset_id}'  —  {face_store.count()} face records\n")

    if args.reset_state:
        print("[state] reset — all images will be re-processed\n")

    if args.all and Path(args.all).is_dir():
        root = Path(args.all)
        print(f"[startup] root: {root}\n")
        results = service.index_all_subfolders(root, dry_run=args.dry_run, reset_state=args.reset_state)
        for stats in results:
            _print_folder_stats(stats, args.dry_run)

        total_images = sum(s.images for s in results)
        total_faces = sum(s.faces for s in results)
        prefix = "[dry-run] " if args.dry_run else ""
        print(f"\n{prefix}[done] {total_images} images | {total_faces} faces indexed")
        print(f"[dataset] '{dataset_id}': {face_store.count()} total face records")

    elif args.folder and Path(args.folder).is_dir():
        stats = service.index_folder(Path(args.folder), dry_run=args.dry_run, reset_state=args.reset_state)
        prefix = "[dry-run] " if args.dry_run else ""
        print(f"\n{prefix}[done] {stats.faces} faces / {stats.images} images")
        print(f"[dataset] '{dataset_id}': {face_store.count()} total face records")

    else:
        parser.print_help()


if __name__ == "__main__":
    main()
