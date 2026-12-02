"""Face-based person roster and person-scoped photo search."""
from __future__ import annotations

from collections import defaultdict
from typing import Optional

from services.models import ImageHit, PersonSummary
from services.hit_helpers import image_hits_from_ids
from services.identity_repository import PersonIdentityRepository
from services.vector_store import VectorStore
from utils.exceptions import NotFoundError, ValidationError


class PersonService:
    """Face-based person roster and person-scoped photo search."""

    def __init__(self, face_store: VectorStore, image_store: VectorStore,
                 identities: PersonIdentityRepository, dataset_id: str):
        self._face_store = face_store
        self._image_store = image_store
        self._identities = identities
        self._dataset_id = dataset_id

    async def get_roster(self, folder_name: str) -> list[PersonSummary]:
        if not folder_name:
            raise ValidationError("folder_name query param required")
        if await self._face_store.count() == 0:
            return []

        face_results = await self._face_store.get(where={"folder_name": folder_name}, include=["metadatas"])
        if not face_results["ids"]:
            return []

        counts: dict[str, int] = defaultdict(int)
        best_crops: dict[str, dict] = {}

        for metadata in face_results["metadatas"]:
            person_id = metadata.get("person_id", "unknown")
            if person_id in ("unknown", "unassigned"):
                continue
            counts[person_id] += 1
            score = metadata.get("det_score", 0.0)
            if person_id not in best_crops or score > best_crops[person_id]["det_score"]:
                best_crops[person_id] = {
                    "face_crop_path": metadata.get("face_crop_path", ""),
                    "det_score": score,
                }

        identities = self._identities.load_all()
        roster = [
            PersonSummary(
                dataset_id=self._dataset_id,
                person_id=person_id,
                face_crop_path=best_crops[person_id]["face_crop_path"],
                name=identities.get(person_id, {}).get("name"),
                count=count,
            )
            for person_id, count in counts.items()
        ]
        return sorted(roster, key=lambda p: -p.count)

    async def search_by_person(self, person_id: str, folder_name: Optional[str]) -> list[ImageHit]:
        if not person_id:
            raise ValidationError("person_id required")
        if await self._face_store.count() == 0:
            return []

        face_where = (
            {"$and": [{"person_id": {"$eq": person_id}}, {"folder_name": {"$eq": folder_name}}]}
            if folder_name else {"person_id": person_id}
        )
        face_results = await self._face_store.get(where=face_where, include=["metadatas"])
        file_ids = list({m["file_id"] for m in face_results["metadatas"] if m.get("file_id")})
        if not file_ids:
            return []

        image_results = await self._image_store.get(ids=file_ids, include=["metadatas"])
        return image_hits_from_ids(image_results, self._dataset_id)

    def label_person(self, person_id: str, name: str) -> None:
        if not person_id or not name:
            raise ValidationError("person_id and name are required")
        try:
            self._identities.set_name(person_id, name)
        except KeyError:
            raise NotFoundError(f"person_id '{person_id}' not found in identities file")
