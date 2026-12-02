"""Wires the sync face-indexing/clustering pipeline (steps 2-3 of
scripts/load_dataset.py) into the live async app, for
controllers/admin_controller.reindex_faces (POST /admin/reindex/faces —
the admin panel's manual "detect faces" action).

FaceIndexingService/FaceClusteringService (services/face_services.py) are
sync, CPU-bound, pipeline-only code — built for the CLI scripts, backed by
SyncPGVectorClient, with no async equivalent (see load_dataset.py's module
docstring for why: InsightFace and scikit-learn's DBSCAN are both sync
APIs, and there's no benefit to an async wrapper around a one-shot batch
call). This module gives the live app a way to reach them without
reopening a Postgres pool and reloading the ~500MB InsightFace model on
every request — both are built once (see app.py's lifespan, mirroring how
embedding_provider and DatasetSessionManager are each built once) and
reused across requests.

Unlike upload_images (which has a local folder of just-staged files to
hand FaceIndexingService directly), `backfill_dataset` below has no local
folder — face detection needs real bytes, so it fetches each image's
bytes itself (from the Drive cache, or Drive) before running detection.
That's deliberate, not just incidental plumbing: it's what lets this same
method both catch up a just-finished upload *and* backfill anything
uploaded before this endpoint existed, with one code path.

Only constructed when Drive is configured (app.py checks config.drive_configured
before building this) since reindex_faces — the only caller — already
fails closed without Drive; there's no reason to pay the model-load cost
at startup for a deployment that can never reach this path.
"""
from __future__ import annotations

import shutil
from collections import defaultdict
from dataclasses import dataclass
from pathlib import Path
from typing import Optional

from config import Settings
from services.clustering import DBSCANClusteringAlgorithm
from services.drive_storage import DriveStorage, DriveStorageError
from services.face_detection import FaceCropWriter, InsightFaceDetector
from services.face_index_state import FaceIndexStateRepository
from services.face_services import FaceClusteringService, FaceIndexingService
from services.identity_repository import PersonIdentityRepository
from services.models import ClusterStats, FaceIndexStats
from services.sync_dataset_registry import DatasetRegistry as SyncDatasetRegistry
from services.sync_pg_vector_store import SyncPGVectorClient

_DRIVE_URI_PREFIX = "drive://"  # same convention as media_service.py / indexing_service.py


@dataclass(frozen=True)
class BackfillResult:
    dataset_id: str
    images_total: int          # every image currently in the dataset's image store
    images_already_done: int   # already had a face-index checkpoint entry — skipped, nothing fetched
    images_processed: int      # actually run through face detection this call
    images_fetch_failed: int   # had bytes to fetch (Drive or local) but the fetch/read failed
    face_stats: tuple          # one FaceIndexStats per folder touched this call
    cluster_stats: Optional[ClusterStats]  # None only when the face collection is still empty

    def to_dict(self) -> dict:
        return {
            "dataset_id": self.dataset_id,
            "images_total": self.images_total,
            "images_already_done": self.images_already_done,
            "images_processed": self.images_processed,
            "images_fetch_failed": self.images_fetch_failed,
            "face_stats": [stats.to_dict() for stats in self.face_stats],
            "cluster_stats": self.cluster_stats.to_dict() if self.cluster_stats else None,
        }


class FaceIndexManager:
    """Builds a per-dataset FaceIndexingService/FaceClusteringService pair
    on demand — cheap (just repository/service wiring against paths that
    already exist, see DatasetRegistry.get_context), unlike the shared
    detector/pg-pool this class owns, which are expensive and built once."""

    def __init__(self, pg_client: SyncPGVectorClient, config: Settings):
        self._pg_client = pg_client
        self._config = config
        self._registry = SyncDatasetRegistry(
            pg_client, config.datasets_dir,
            image_dims=config.pg_image_dims, face_dims=config.pg_face_dims, doc_dims=config.pg_doc_dims,
        )
        self._detector = InsightFaceDetector(
            model_name=config.insightface_model_name,
            providers=config.insightface_providers,
            det_width=config.insightface_det_width,
            det_height=config.insightface_det_height,
            min_score=config.min_face_detection_score,
        )

    @classmethod
    def create(cls, config: Settings) -> "FaceIndexManager":
        """Opens its own SyncPGVectorClient pool, separate from the app's
        AsyncConnectionPool (app.py's `pg_client`) — same "two Postgres
        clients, deliberately" rationale as load_dataset.py, just kept
        alive for the app's lifetime instead of one script run. Call
        `close()` on app shutdown to release it (see app.py's lifespan)."""
        pg_client = SyncPGVectorClient.connect(
            config.pg_dsn, min_size=config.pg_pool_min_size, max_size=config.pg_pool_max_size,
        )
        return cls(pg_client, config)

    def backfill_dataset(self, dataset_id: str, drive_storage: Optional[DriveStorage] = None) -> BackfillResult:
        """Runs steps 2+3 of load_dataset.py's pipeline (face indexing then
        person clustering) against every image currently in `dataset_id`'s
        image store — entirely blocking (InsightFace + DBSCAN + network
        fetches) — callers on the async side MUST invoke this via
        run_in_threadpool, same as IndexingService already does for its
        embedding calls.

        Incremental like face_indexer.py always was: file_ids already in
        the face-index checkpoint (context.face_index_state_file) are
        skipped — bytes for those are never even fetched — so re-running
        this after a previous run (or after uploads that already got
        caught up) only does work for what's actually new.
        """
        context = self._registry.get_context(dataset_id)
        image_store = self._registry.open_image_store(context)
        face_store = self._registry.open_face_store(context)

        all_images = image_store.get(include=["metadatas"])
        ids: list[str] = all_images["ids"]
        metadatas: list[dict] = all_images["metadatas"]

        state_repository = FaceIndexStateRepository(context.face_index_state_file)
        already_done = state_repository.load()

        # Group the file_ids that still need face detection by folder_name —
        # FaceIndexingService.index_folder wants one real directory per
        # call, same as the CLI pipeline always gave it one event folder at
        # a time.
        groups: dict[str, list[tuple[str, dict]]] = defaultdict(list)
        for file_id, metadata in zip(ids, metadatas):
            if file_id in already_done:
                continue
            groups[metadata.get("folder_name") or "unknown"].append((file_id, metadata))

        images_already_done = len(ids) - sum(len(records) for records in groups.values())

        crop_writer = FaceCropWriter(output_dir=context.face_crops_dir, padding=self._config.face_crop_padding)
        face_indexing_service = FaceIndexingService(face_store, self._detector, crop_writer, state_repository)

        face_stats: list[FaceIndexStats] = []
        images_fetch_failed = 0
        tmp_root = context.face_crops_dir.parent / "_reindex_tmp"

        try:
            for folder_name, records in groups.items():
                folder_dir = tmp_root / folder_name
                folder_dir.mkdir(parents=True, exist_ok=True)
                drive_refs: dict[str, dict] = {}

                for file_id, metadata in records:
                    filename = metadata.get("filename") or Path(file_id).name
                    dest_path = folder_dir / filename
                    filepath = metadata.get("filepath", "")

                    try:
                        if filepath.startswith(_DRIVE_URI_PREFIX):
                            drive_file_id = filepath[len(_DRIVE_URI_PREFIX):]
                            if drive_storage is not None:
                                content = drive_storage.download_bytes(drive_file_id)
                            else:
                                images_fetch_failed += 1
                                continue
                            dest_path.write_bytes(content)
                            if metadata.get("drive_url"):
                                drive_refs[filename] = {"file_id": drive_file_id, "drive_url": metadata["drive_url"]}
                        else:
                            # Not Drive-backed — a pre-Drive local file, or a
                            # dataset loaded straight from disk via
                            # scripts/load_dataset.py. Use it directly if it
                            # still exists; those datasets don't normally
                            # need this endpoint at all (load_dataset.py
                            # already ran steps 2-3 for them), but this
                            # keeps backfill correct rather than silently
                            # dropping the file if it does end up here.
                            local_path = Path(filepath)
                            if not local_path.is_file():
                                images_fetch_failed += 1
                                continue
                            dest_path.write_bytes(local_path.read_bytes())
                    except (OSError, DriveStorageError):
                        images_fetch_failed += 1
                        continue

                if any(dest.is_file() for dest in folder_dir.iterdir()):
                    face_stats.append(face_indexing_service.index_folder(folder_dir, drive_refs=drive_refs))
        finally:
            shutil.rmtree(tmp_root, ignore_errors=True)

        cluster_stats: Optional[ClusterStats] = None
        if face_store.count() > 0:
            algorithm = DBSCANClusteringAlgorithm(
                eps=self._config.dbscan_eps, min_samples=self._config.dbscan_min_samples,
            )
            identities = PersonIdentityRepository(context.identities_file)
            clustering_service = FaceClusteringService(
                face_store, algorithm, identities, self._config.ingest_batch_size,
            )
            cluster_stats = clustering_service.cluster(reset=False)

        images_processed = sum(stats.images for stats in face_stats)
        return BackfillResult(
            dataset_id=dataset_id,
            images_total=len(ids),
            images_already_done=images_already_done,
            images_processed=images_processed,
            images_fetch_failed=images_fetch_failed,
            face_stats=tuple(face_stats),
            cluster_stats=cluster_stats,
        )

    def close(self) -> None:
        self._pg_client.close()
