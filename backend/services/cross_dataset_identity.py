"""Cross-dataset person resolution via face-embedding similarity.

Person identity is only ever computed *within* one dataset — cluster.py's
DBSCAN pass assigns person_001/002/... per dataset, and a name typed into
the People tab is written to that one dataset's person_identities.json.
Nothing links "person_003 in dataset A" to "person_017 in dataset B", even
when they are, face for face, the same human being.

That gap is invisible while browsing — a face is instantly recognizable
from its crop no matter which dataset it came from — but it breaks text
search across multiple active datasets: services.text_matching.PersonMatcher
only ever checks the *named* identities of the one dataset it belongs to
(see services/dataset_session.py), so a person named "Leena" in dataset A
is simply not found by name in dataset B, even though her face is sitting
right there, unlabeled, in one of dataset B's clusters. Narrowing the
active set down to just dataset A "fixes" it only because that's the one
dataset where the name lookup was ever going to succeed.

This module closes that gap after the fact: given the face embedding of a
person already matched by name in one dataset, it searches every *other*
active dataset's face store for the same face and resolves it to whatever
local cluster — named or not — it belongs to there. That's the same
signal a person's own eyes use when they recognize a face crop across
datasets, just applied automatically. See controllers/search_controller.py
for where this gets called, after each dataset's own search has run.
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Optional

import numpy as np

from services.models import ImageHit
from services.hit_helpers import image_hits_from_ids
from services.vector_store import VectorStore

_UNRESOLVED_PERSON_IDS = ("unassigned", "unknown")


@dataclass(frozen=True)
class CrossDatasetPersonMatch:
    dataset_id: str
    person_id: Optional[str]   # the local cluster id resolved in the target dataset, if any
    hits: tuple


async def person_face_centroid(face_store: VectorStore, person_id: str) -> Optional[np.ndarray]:
    """Average, re-normalized embedding for every face already assigned to
    `person_id` — the same face this person is recognized by everywhere
    else in the app. None if the dataset has no faces under that id."""
    result = await face_store.get(where={"person_id": person_id}, include=["embeddings"])
    embeddings = result.get("embeddings") if result else None
    if embeddings is None or len(embeddings) == 0:
        return None
    vecs = np.asarray(embeddings, dtype=float)
    centroid = vecs.mean(axis=0)
    norm = float(np.linalg.norm(centroid))
    return centroid / norm if norm else centroid


async def find_person_in_dataset(
    target_face_store: VectorStore,
    target_image_store: VectorStore,
    target_dataset_id: str,
    centroid: np.ndarray,
    threshold: float,
) -> Optional[CrossDatasetPersonMatch]:
    """Search `target_face_store` for the same face `centroid` describes.

    Two steps, so recall matches what a same-dataset name search would give:
      1. ANN-probe the closest faces to the centroid, to find *which* local
         person_id (if any) this face was already clustered under there —
         a plain top-K probe undercounts a person who appears in more
         photos than the probe size.
      2. If a local cluster was found, pull *every* face filed under that
         person_id (not just the nearest neighbours), the same way a
         same-dataset name match returns every one of that person's
         photos. Falls back to just the thresholded probe hits when the
         matching faces were never clustered (still "unassigned").
    Returns None if nothing in the target dataset is a close enough face
    match.
    """
    face_count = await target_face_store.count()
    if face_count == 0:
        return None

    n_probe = min(face_count, 25)
    probe = await target_face_store.query(
        embeddings=[centroid.tolist()], n_results=n_probe,
        include=["metadatas", "distances"],
    )
    if not probe.get("ids") or not probe["ids"][0]:
        return None

    close = [
        (dist, meta) for dist, meta in zip(probe["distances"][0], probe["metadatas"][0])
        if dist <= threshold
    ]
    if not close:
        return None

    cluster_votes: dict[str, int] = {}
    for _, meta in close:
        pid = meta.get("person_id")
        if pid and pid not in _UNRESOLVED_PERSON_IDS:
            cluster_votes[pid] = cluster_votes.get(pid, 0) + 1
    resolved_person_id = max(cluster_votes, key=cluster_votes.get) if cluster_votes else None

    if resolved_person_id:
        full = await target_face_store.get(where={"person_id": resolved_person_id}, include=["metadatas"])
        file_ids = list({m["file_id"] for m in full["metadatas"] if m.get("file_id")})
    else:
        file_ids = list({meta["file_id"] for _, meta in close if meta.get("file_id")})

    if not file_ids:
        return None

    image_results = await target_image_store.get(ids=file_ids, include=["metadatas"])
    hits: tuple[ImageHit, ...] = tuple(image_hits_from_ids(image_results, target_dataset_id))
    if not hits:
        return None
    return CrossDatasetPersonMatch(dataset_id=target_dataset_id, person_id=resolved_person_id, hits=hits)
