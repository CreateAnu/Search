"""cluster.py — DBSCAN face clustering for InsightFace/ArcFace embeddings.

Pulls all 512-dim face embeddings from the face vector store, groups
them into person identities, writes person_id back to every face
record, and saves person_identities.json for server.py.

All clustering logic lives in `services/face_services.py` /
`services/clustering.py`; this script only parses CLI arguments,
builds the dependency graph, and prints a human-readable summary.

Usage:
  python scripts/cluster.py                     # cluster with defaults from config
  python scripts/cluster.py --eps 0.45          # looser (merges more across years/angles)
  python scripts/cluster.py --eps 0.35          # tighter (more precise, more splits)
  python scripts/cluster.py --min-samples 3     # require 3+ faces to form a person
  python scripts/cluster.py --reset             # wipe all person_ids, re-cluster from scratch
  python scripts/cluster.py --stats             # show current state, no changes made
"""
from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import argparse


from config import Config
from services.sync_pg_vector_store import SyncPGVectorClient
from services.clustering import DBSCANClusteringAlgorithm
from services.sync_dataset_registry import DatasetRegistry
from services.face_services import FaceClusteringService
from services.identity_repository import PersonIdentityRepository
from services.sync_vector_store import VectorStore


def build_clustering_service(config: Config, dataset_id: str, eps: float, min_samples: int) -> tuple[FaceClusteringService, VectorStore]:
    pg_client = SyncPGVectorClient.connect(
        config.pg_dsn, min_size=config.pg_pool_min_size, max_size=config.pg_pool_max_size,
    )
    registry = DatasetRegistry(
        pg_client, config.datasets_dir,
        image_dims=config.pg_image_dims, face_dims=config.pg_face_dims, doc_dims=config.pg_doc_dims,
    )
    context = registry.get_context(dataset_id)
    face_store = registry.open_face_store(context)

    algorithm = DBSCANClusteringAlgorithm(eps=eps, min_samples=min_samples)
    identities = PersonIdentityRepository(context.identities_file)

    service = FaceClusteringService(face_store, algorithm, identities, config.ingest_batch_size)
    return service, face_store


def _print_stats(counts: dict) -> None:
    persons = sorted(counts["persons"].items(), key=lambda item: -item[1])
    print(f"\n{'─' * 52}")
    print(f"  face_embeddings  total : {counts['total']}")
    print(f"  unassigned             : {counts['unassigned']}")
    print(f"  unknown (singletons)   : {counts['unknown']}")
    print(f"  unique persons         : {len(persons)}")
    print(f"{'─' * 52}")
    if persons:
        print("  top 15 persons by face count:")
        for person_id, count in persons[:15]:
            print(f"    {person_id:<14}  {count} faces")
    print(f"{'─' * 52}\n")


def _print_cluster_result(result) -> None:
    print(f"\n{'─' * 52}")
    print(f"  {result.person_count} unique persons identified")
    print(f"  {result.noise_count} unassigned (singletons / noise)")
    print("  top 10 persons:")
    for identity in result.identities[:10]:
        label = f" ({identity.name})" if identity.name else ""
        print(f"    {identity.person_id}{label:<20}  {identity.count} faces")
    print(f"{'─' * 52}")
    print("\n  Next step → open server.py and confirm /persons and /search/person are wired up\n")


def main() -> None:
    parser = argparse.ArgumentParser(description="DBSCAN face clustering for archive face_embeddings")
    parser.add_argument("--dataset", default=None, help="Dataset id to cluster (default from SEARCH_DEFAULT_DATASET)")
    parser.add_argument("--eps", type=float, default=None,
                         help="Cosine distance threshold (default from config). "
                              "Higher = looser clusters, lower = tighter.")
    parser.add_argument("--min-samples", type=int, default=None,
                         help="Min faces per cluster (default from config). "
                              "Faces below this count become 'unknown'.")
    parser.add_argument("--reset", action="store_true",
                         help="Ignore saved names, re-cluster from scratch.")
    parser.add_argument("--stats", action="store_true",
                         help="Show current person_id distribution only. No changes made.")
    args = parser.parse_args()

    config = Config.from_env()
    dataset_id = args.dataset or config.default_dataset_id
    eps = args.eps if args.eps is not None else config.dbscan_eps
    min_samples = args.min_samples if args.min_samples is not None else config.dbscan_min_samples

    service, face_store = build_clustering_service(config, dataset_id, eps, min_samples)
    print(f"[dataset] '{dataset_id}'  —  {face_store.count()} face records\n")

    if args.stats:
        _print_stats(service.person_face_counts())
        return

    if face_store.count() == 0:
        print("[cluster] face collection is empty — run face_indexer.py first")
        return

    print(f"[cluster] DBSCAN  eps={eps}  min_samples={min_samples}  metric=cosine ...")
    result = service.cluster(reset=args.reset)
    _print_cluster_result(result)


if __name__ == "__main__":
    main()
