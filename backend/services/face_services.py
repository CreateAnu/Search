"""Application services for face indexing and person clustering.

Same shape as `services.py`: each service has one job, depends only on
injected abstractions (a `VectorStore`, a `FaceDetector`, a clustering
algorithm, repositories), and does not touch Flask, CLI parsing, or
global state. This is what lets `face_indexer.py` and `cluster.py`
become a few lines of wiring plus argument parsing.
"""
from __future__ import annotations

from collections import defaultdict
from dataclasses import dataclass
from pathlib import Path
from typing import Callable, List, Set

import numpy as np

from utils.exceptions import EmptyCollectionError, ValidationError
from services.face_detection import FaceCropWriter, FaceDetector, read_image
from services.face_index_state import FaceIndexStateRepository
from services.identity_repository import PersonIdentityRepository
from services.models import ClusterStats, FaceIndexStats, PersonIdentity
from services.text_matching import extract_year
from services.vector_store import VectorStore

VALID_IMAGE_EXTENSIONS = (".jpg", ".jpeg", ".png", ".webp", ".bmp", ".tif", ".tiff")

UNASSIGNED_PERSON_ID = "unassigned"
UNKNOWN_PERSON_ID = "unknown"


@dataclass(frozen=True)
class ImageFaceResult:
    """Outcome of running face detection on a single image."""

    face_count: int
    status: str  # "ok" | "no_faces" | "failed" | "dry_run"


class FaceIndexingService:
    """Detects faces in event-folder images and stores their embeddings.

    A dry run and a resumable checkpoint are both first-class options
    rather than bolted-on flags, since re-running indexing over a large,
    growing photo archive (without redoing already-processed images) is
    the normal way this service gets used.
    """

    def __init__(
        self,
        face_store: VectorStore,
        detector: FaceDetector,
        crop_writer: FaceCropWriter,
        state_repository: FaceIndexStateRepository,
        image_reader: Callable = read_image,
    ):
        self._store = face_store
        self._detector = detector
        self._crop_writer = crop_writer
        self._state = state_repository
        self._read_image = image_reader

    def index_image(self, path: Path, file_id: str, folder_name: str, year: str,
                     dry_run: bool = False, drive_ref: dict | None = None) -> ImageFaceResult:
        """`drive_ref`, when given, is {"file_id", "drive_url"} for a file
        already uploaded to Google Drive — see IndexingService.index_folder's
        docstring (services/indexing_service.py) for the same convention on
        the image-indexing side, which this mirrors so a face record's
        `filepath` resolves the same way (`drive://<file_id>`, via
        media_service.py's _load_image_bytes) instead of pointing at a local
        staging path that may not exist by the time anything reads it back.
        `path` itself must still be a real local file — face *detection*
        always needs actual bytes to run cv2/InsightFace against — this only
        changes what gets written into the stored metadata afterward."""
        image = self._read_image(path)
        if image is None:
            return ImageFaceResult(0, "failed")

        try:
            faces = self._detector.detect(image)
        except Exception:
            return ImageFaceResult(0, "failed")

        if not faces:
            return ImageFaceResult(0, "no_faces")
        if dry_run:
            return ImageFaceResult(len(faces), "dry_run")

        for index, face in enumerate(faces):
            face_id = f"{file_id}/face{index}"
            # Face crops are always written to local disk regardless of
            # where the original lives — they're small generated artifacts,
            # not the source of record, so there's no Drive round-trip to
            # save here the way there is for the original upload.
            crop_path = self._crop_writer.save(image, face.bbox, folder_name, path.name, index)
            metadata = {
                "file_id": file_id,
                "filepath": f"drive://{drive_ref['file_id']}" if drive_ref else str(path),
                "filename": path.name,
                "folder_name": folder_name,
                "year": year,
                "face_crop_path": str(crop_path),
                "bbox": list(face.bbox),
                "det_score": face.det_score,
                "person_id": UNASSIGNED_PERSON_ID,  # filled in by FaceClusteringService
            }
            if drive_ref:
                metadata["drive_url"] = drive_ref["drive_url"]
            self._store.upsert(ids=[face_id], embeddings=[face.embedding], metadatas=[metadata])

        return ImageFaceResult(len(faces), "ok")

    def index_folder(self, folder: Path, dry_run: bool = False,
                      reset_state: bool = False, drive_refs: dict[str, dict] | None = None) -> FaceIndexStats:
        if not folder.is_dir():
            raise ValidationError(f"folder not found: {folder}")

        folder_name = folder.name
        year = extract_year(folder_name)
        processed = set() if (dry_run or reset_state) else self._state.load()

        images = faces = no_face = skipped = failed = 0

        for entry in sorted(folder.iterdir()):
            if not entry.is_file() or entry.suffix.lower() not in VALID_IMAGE_EXTENSIONS:
                continue

            file_id = f"{folder_name}/{entry.name}"
            if file_id in processed:
                skipped += 1
                continue

            drive_ref = (drive_refs or {}).get(entry.name)
            result = self.index_image(entry, file_id, folder_name, year, dry_run=dry_run, drive_ref=drive_ref)
            images += 1

            if result.status == "ok" or result.status == "dry_run":
                faces += result.face_count
            elif result.status == "no_faces":
                no_face += 1
            else:
                failed += 1

            if not dry_run:
                processed.add(file_id)

        if not dry_run:
            self._state.save(processed)

        return FaceIndexStats(
            folder=folder_name, images=images, faces=faces,
            no_face=no_face, skipped=skipped, failed=failed,
        )

    def index_all_subfolders(self, root: Path, dry_run: bool = False,
                              reset_state: bool = False) -> List[FaceIndexStats]:
        if not root.is_dir():
            raise ValidationError(f"root not found: {root}")
        return [
            self.index_folder(entry, dry_run=dry_run, reset_state=reset_state)
            for entry in sorted(root.iterdir(), key=lambda e: e.name)
            if entry.is_dir()
        ]


class FaceClusteringService:
    """Groups indexed face embeddings into person identities via clustering."""

    def __init__(
        self,
        face_store: VectorStore,
        algorithm,
        identities: PersonIdentityRepository,
        batch_size: int,
    ):
        self._store = face_store
        self._algorithm = algorithm
        self._identities = identities
        self._batch_size = batch_size

    def cluster(self, reset: bool = False) -> ClusterStats:
        if self._store.count() == 0:
            raise EmptyCollectionError("face collection is empty — run face_indexer.py first")

        data = self._store.get_all_with_embeddings()
        ids = data["ids"]
        metadatas = data["metadatas"]
        embeddings = np.array(data["embeddings"], dtype=np.float32)

        labels = self._algorithm.fit_predict(embeddings)
        clusters: dict = defaultdict(list)
        for index, label in enumerate(labels):
            clusters[label].append(index)

        existing_identities = {} if reset else self._identities.load_all()

        valid_clusters = [(label, indices) for label, indices in clusters.items() if label != -1]

        # Decide which person_id each cluster keeps. Rank (Nth largest
        # cluster this run) is NOT a stable identifier across runs — as
        # clusters grow/shrink or a merged dataset's faces get combined,
        # the same person can land at a different rank each time, which
        # silently reassigns their saved name to whoever now occupies
        # that rank. Instead, each cluster inherits the person_id that a
        # majority of its member faces already carried into this run
        # (from the previous clustering pass, or copied over verbatim —
        # namespaced — by a dataset merge). Only clusters with no such
        # incumbent, or that lose a collision to a stronger claim, mint
        # a fresh rank-based id.
        claims = [
            (label, indices) + self._incumbent_person_id(indices, metadatas, existing_identities)
            for label, indices in valid_clusters
        ]

        # Resolve collisions: two clusters can claim the same incumbent
        # id (e.g. a person's original cluster split into two this run).
        # The cluster with more members carrying that id wins it; the
        # other falls through to the fresh-id path below.
        winning_label_for_id: dict = {}
        for label, _indices, candidate_id, votes in claims:
            if candidate_id is None:
                continue
            current = winning_label_for_id.get(candidate_id)
            if current is None or votes > current[1]:
                winning_label_for_id[candidate_id] = (label, votes)

        assigned_ids: dict = {label: person_id for person_id, (label, _votes) in winning_label_for_id.items()}

        # Remaining clusters get fresh, never-before-used rank-style ids,
        # largest cluster first (cosmetic — keeps person_001 meaning
        # "biggest new person" the way it always has).
        used_ids: Set[str] = set(assigned_ids.values())
        unclaimed = sorted(
            (item for item in claims if item[0] not in assigned_ids),
            key=lambda item: len(item[1]),
            reverse=True,
        )
        next_number = 1
        for label, _indices, _candidate_id, _votes in unclaimed:
            person_id = f"person_{next_number:03d}"
            while person_id in used_ids:
                next_number += 1
                person_id = f"person_{next_number:03d}"
            assigned_ids[label] = person_id
            used_ids.add(person_id)
            next_number += 1

        identities: List[PersonIdentity] = []
        updates: List[tuple] = []

        ordered_clusters = sorted(valid_clusters, key=lambda item: len(item[1]), reverse=True)
        for label, indices in ordered_clusters:
            person_id = assigned_ids[label]
            best_index = max(indices, key=lambda i: metadatas[i].get("det_score", 0.0))
            previous_record = existing_identities.get(person_id)

            identities.append(PersonIdentity(
                person_id=person_id,
                rep_crop_path=metadatas[best_index].get("face_crop_path", ""),
                name=previous_record.get("name") if previous_record else None,
                count=len(indices),
            ))
            for index in indices:
                updated_metadata = dict(metadatas[index])
                updated_metadata["person_id"] = person_id
                updates.append((ids[index], updated_metadata))

        for index in clusters.get(-1, []):
            updated_metadata = dict(metadatas[index])
            updated_metadata["person_id"] = UNKNOWN_PERSON_ID
            updates.append((ids[index], updated_metadata))

        self._write_updates_in_batches(updates)
        self._identities.save_all([identity.to_dict() for identity in identities])

        noise_count = len(clusters.get(-1, []))
        return ClusterStats(person_count=len(identities), noise_count=noise_count,
                             identities=tuple(identities))

    @staticmethod
    def _incumbent_person_id(indices: list, metadatas: list, existing_identities: dict) -> tuple:
        """The person_id most of this cluster's faces already carried in
        (majority vote), plus how many members back it. Faces that were
        previously unassigned/unknown, or whose old id has no matching
        identity record, don't cast a vote — there's no prior name to
        protect for them, so they shouldn't be able to "steal" an id
        away from a cluster that actually has one."""
        votes: dict = defaultdict(int)
        for index in indices:
            previous_id = metadatas[index].get("person_id")
            if previous_id in (None, UNASSIGNED_PERSON_ID, UNKNOWN_PERSON_ID):
                continue
            if previous_id not in existing_identities:
                continue
            votes[previous_id] += 1

        if not votes:
            return None, 0

        best_id = max(votes, key=votes.get)
        return best_id, votes[best_id]

    def person_face_counts(self) -> dict:
        """Read-only summary of the current person_id distribution (no writes)."""
        if self._store.count() == 0:
            return {"total": 0, "unassigned": 0, "unknown": 0, "persons": {}}

        metadatas = self._store.get(include=["metadatas"])["metadatas"]
        counts: dict = defaultdict(int)
        for metadata in metadatas:
            counts[metadata.get("person_id", UNASSIGNED_PERSON_ID)] += 1

        unassigned = counts.pop(UNASSIGNED_PERSON_ID, 0)
        unknown = counts.pop(UNKNOWN_PERSON_ID, 0)
        return {
            "total": len(metadatas),
            "unassigned": unassigned,
            "unknown": unknown,
            "persons": dict(counts),
        }

    def _write_updates_in_batches(self, updates: List[tuple]) -> None:
        for start in range(0, len(updates), self._batch_size):
            chunk = updates[start:start + self._batch_size]
            self._store.update(ids=[item[0] for item in chunk], metadatas=[item[1] for item in chunk])