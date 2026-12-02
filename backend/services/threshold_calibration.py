"""Empirical threshold calibration.

`SEARCH_IMAGE_THRESHOLD` was picked for CLIP's cross-modal quirk (see
the old .env.example comment) and has never actually been re-measured
against the Nomic embeddings now in use — nomic-embed-text-v1.5 and
nomic-embed-vision-v1.5 are trained to share one latent space, so there's
no reason to assume the old distance distribution still holds.

This computes real distance statistics from whatever is already indexed
instead of guessing. Two levels of confidence:

  - `image_to_image_stats` needs nothing extra — same-folder vs.
    different-folder image pairs as a rough proxy for "should probably
    match" vs. "probably shouldn't". Fast, zero setup, but only a proxy:
    folder-mates aren't guaranteed to look alike, and this never touches
    text embeddings at all, while the threshold it's meant to inform
    (SEARCH_IMAGE_THRESHOLD) actually gates *text*-to-image distance.

  - `text_to_image_stats` is the real thing: given a handful of
    {query text: [expected file_ids]} pairs a person supplies, it measures
    query→expected-match distance (true positives) against
    query→random-other-image distance (true negatives). This is the
    number that actually matters.

Kept dependency-free beyond numpy (already a hard requirement elsewhere in
this codebase) and framework-agnostic so it's usable from a script or a
test with plain in-memory data.
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Dict, List, Optional, Tuple

import numpy as np

from services.embedding_providers import TextEmbeddingProvider


@dataclass(frozen=True)
class DistanceStats:
    label: str
    count: int
    p5: float
    p25: float
    p50: float
    p75: float
    p95: float
    min: float
    max: float

    def to_dict(self) -> dict:
        return {
            "label": self.label, "count": self.count,
            "p5": self.p5, "p25": self.p25, "p50": self.p50,
            "p75": self.p75, "p95": self.p95, "min": self.min, "max": self.max,
        }


def _cosine_distance(a: np.ndarray, b: np.ndarray) -> float:
    denom = (float(np.linalg.norm(a)) * float(np.linalg.norm(b))) or 1.0
    return 1.0 - float(np.dot(a, b) / denom)


def _percentiles(distances: List[float], label: str) -> Optional[DistanceStats]:
    if not distances:
        return None
    arr = np.asarray(distances, dtype=float)
    return DistanceStats(
        label=label, count=len(arr),
        p5=float(np.percentile(arr, 5)), p25=float(np.percentile(arr, 25)),
        p50=float(np.percentile(arr, 50)), p75=float(np.percentile(arr, 75)),
        p95=float(np.percentile(arr, 95)),
        min=float(arr.min()), max=float(arr.max()),
    )


def image_to_image_stats(
    image_data: dict, max_pairs_per_class: int = 20000, seed: int = 0,
) -> Tuple[Optional[DistanceStats], Optional[DistanceStats]]:
    """Same-folder vs. different-folder image-image cosine distance.

    Random pairs rather than the full O(n^2) comparison — plenty for
    stable percentiles even on a large archive, and stays fast without
    needing to load any embedding model (these vectors already exist).

    `image_data` is whatever `VectorStore.get_all_with_embeddings()`
    returns — sync or async doesn't matter here, since this function
    itself is plain synchronous computation. Fetch it with `await` first
    if the store is the app's async PGVectorStore (see
    controllers/admin_controller.py's calibrate_threshold for that case);
    call it directly if using the sync CLI store (scripts/calibrate_threshold.py).
    """
    ids = image_data["ids"]
    if len(ids) < 2:
        return None, None

    embeddings = np.asarray(image_data["embeddings"], dtype=float)
    folders = [m.get("folder_name", "") for m in image_data["metadatas"]]
    n = len(ids)

    rng = np.random.default_rng(seed)
    same_folder: List[float] = []
    diff_folder: List[float] = []

    max_attempts = max_pairs_per_class * 40
    attempts = 0
    while (len(same_folder) < max_pairs_per_class or len(diff_folder) < max_pairs_per_class) \
            and attempts < max_attempts:
        attempts += 1
        i, j = rng.integers(0, n, size=2)
        if i == j:
            continue
        distance = _cosine_distance(embeddings[i], embeddings[j])
        if folders[i] and folders[i] == folders[j]:
            if len(same_folder) < max_pairs_per_class:
                same_folder.append(distance)
        elif len(diff_folder) < max_pairs_per_class:
            diff_folder.append(distance)

    return (
        _percentiles(same_folder, "same-folder image pairs (proxy positives)"),
        _percentiles(diff_folder, "different-folder image pairs (proxy negatives)"),
    )


def text_to_image_stats(
    image_data: dict,
    text_embedder: TextEmbeddingProvider,
    labeled_queries: Dict[str, List[str]],
    negatives_per_query: int = 200,
    seed: int = 0,
) -> Tuple[Optional[DistanceStats], Optional[DistanceStats]]:
    """Real cross-modal calibration from person-supplied ground truth.

    `labeled_queries` is {query text: [expected file_ids]} — file_ids
    matching whatever IndexingService used (`"{folder_name}/{filename}"`).
    Unknown file_ids are silently skipped rather than raising, so a typo
    in one entry doesn't blow up an otherwise-useful calibration run.

    `image_data` — see image_to_image_stats' docstring above; same
    already-fetched-embeddings contract.
    """
    all_ids = image_data["ids"]
    if not all_ids:
        return None, None
    embeddings = {file_id: np.asarray(vec, dtype=float) for file_id, vec in zip(all_ids, image_data["embeddings"])}

    rng = np.random.default_rng(seed)
    positives: List[float] = []
    negatives: List[float] = []

    for query_text, expected_ids in labeled_queries.items():
        query_vec = np.asarray(text_embedder.embed_text(query_text), dtype=float)
        expected_set = set(expected_ids)

        for file_id in expected_ids:
            vec = embeddings.get(file_id)
            if vec is not None:
                positives.append(_cosine_distance(vec, query_vec))

        candidates = [i for i in all_ids if i not in expected_set]
        if candidates:
            sample_size = min(negatives_per_query, len(candidates))
            sample = rng.choice(candidates, size=sample_size, replace=False)
            for file_id in sample:
                negatives.append(_cosine_distance(embeddings[file_id], query_vec))

    return (
        _percentiles(positives, "query -> expected-match distance (true positives)"),
        _percentiles(negatives, "query -> random-other-image distance (true negatives)"),
    )


def suggest_threshold(positives: Optional[DistanceStats], negatives: Optional[DistanceStats]) -> Optional[float]:
    """Midpoint between 'catches nearly all positives' (their 95th
    percentile distance) and 'starts admitting negatives' (their 5th
    percentile distance). Not a statistically optimal cutoff — just an
    explainable starting point meant to be sanity-checked against real
    search results, not applied blindly.

    Returns None when positives and negatives overlap too much to suggest
    a single clean cutoff (more/better-varied queries needed).
    """
    if positives is None or negatives is None:
        return None
    if positives.p95 >= negatives.p5:
        return None
    return round((positives.p95 + negatives.p5) / 2, 3)
