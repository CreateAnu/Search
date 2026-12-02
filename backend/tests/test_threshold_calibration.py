"""Tests for services/threshold_calibration.py — the empirical-calibration
math backing scripts/calibrate_threshold.py (and, per the fix plan's P2 #7,
the admin-panel calibration action it should eventually be surfaced as
instead of a CLI-only script).

The module is deliberately framework-agnostic (see its own module
docstring: "usable from a script or a test with plain in-memory data") —
these are the tests that promise implies but that didn't exist yet. All
in-memory, no live Postgres/Chroma needed.
"""
from __future__ import annotations

from services.threshold_calibration import (
    DistanceStats,
    image_to_image_stats,
    suggest_threshold,
    text_to_image_stats,
)


class _FakeTextEmbedder:
    """embed_text() always returns the same fixed vector — enough to
    control which images end up "close" vs. "far" in a test."""

    def __init__(self, vector):
        self._vector = vector

    def embed_text(self, query: str):
        return self._vector


# Two tight clusters, near-orthogonal to each other — see the sanity-check
# in this task's transcript: within-cluster distance ~1e-6, cross-cluster
# distance ~1.0. Folder "A" and folder "B" below map onto these clusters.
_CLUSTER_A = [[1, 0, 0], [0.999, 0.001, 0], [0.998, 0.002, 0]]
_CLUSTER_B = [[0, 1, 0], [0.001, 0.999, 0], [0.002, 0.998, 0]]


def test_image_to_image_stats_separates_same_vs_different_folder():
    ids = [f"folder-a/img{i}.jpg" for i in range(3)] + [f"folder-b/img{i}.jpg" for i in range(3)]
    embeddings = _CLUSTER_A + _CLUSTER_B
    metadatas = [{"folder_name": "folder-a"}] * 3 + [{"folder_name": "folder-b"}] * 3
    image_data = {"ids": ids, "embeddings": embeddings, "metadatas": metadatas}

    same_folder, diff_folder = image_to_image_stats(image_data, max_pairs_per_class=20, seed=0)

    assert same_folder is not None and diff_folder is not None
    assert same_folder.count > 0
    assert diff_folder.count > 0
    # The actual thing under test: pairs get correctly bucketed by whether
    # they share a folder_name, not just "some pairs are close and some
    # are far" — a shuffled bucketing could still produce two non-empty
    # groups without this holding.
    assert same_folder.max < diff_folder.min


def test_image_to_image_stats_returns_none_with_fewer_than_two_images():
    image_data = {"ids": ["only-one/img.jpg"], "embeddings": [[1, 0, 0]], "metadatas": [{"folder_name": "only-one"}]}
    same_folder, diff_folder = image_to_image_stats(image_data)
    assert same_folder is None
    assert diff_folder is None


def test_text_to_image_stats_separates_expected_match_from_random_others():
    ids = ["evt/expected.jpg", "evt/other1.jpg", "evt/other2.jpg", "evt/other3.jpg"]
    embeddings = [_CLUSTER_A[0], _CLUSTER_B[0], _CLUSTER_B[1], _CLUSTER_B[2]]
    metadatas = [{"folder_name": "evt"}] * 4
    image_data = {"ids": ids, "embeddings": embeddings, "metadatas": metadatas}
    embedder = _FakeTextEmbedder(_CLUSTER_A[1])  # near "expected.jpg", far from the rest

    positives, negatives = text_to_image_stats(
        image_data, embedder,
        labeled_queries={"a query with one known match": ["evt/expected.jpg"]},
        negatives_per_query=10, seed=0,
    )

    assert positives is not None and positives.count == 1
    assert negatives is not None and negatives.count == 3
    assert positives.max < negatives.min


def test_text_to_image_stats_silently_skips_unknown_file_ids():
    """A typo'd file_id in a person-supplied queries.json shouldn't blow
    up an otherwise-useful calibration run — see the module docstring."""
    image_data = {"ids": ["evt/real.jpg"], "embeddings": [_CLUSTER_A[0]], "metadatas": [{"folder_name": "evt"}]}
    embedder = _FakeTextEmbedder(_CLUSTER_A[1])

    positives, negatives = text_to_image_stats(
        image_data, embedder,
        labeled_queries={"query": ["evt/real.jpg", "evt/typo-does-not-exist.jpg"]},
        seed=0,
    )

    assert positives.count == 1  # only the real file_id contributed


def test_suggest_threshold_returns_midpoint_when_cleanly_separated():
    positives = DistanceStats(label="pos", count=10, p5=0.1, p25=0.15, p50=0.2, p75=0.25, p95=0.3, min=0.05, max=0.35)
    negatives = DistanceStats(label="neg", count=10, p5=0.6, p25=0.65, p50=0.7, p75=0.75, p95=0.8, min=0.55, max=0.85)

    threshold = suggest_threshold(positives, negatives)

    assert threshold == round((0.3 + 0.6) / 2, 3)


def test_suggest_threshold_returns_none_when_overlapping():
    positives = DistanceStats(label="pos", count=10, p5=0.1, p25=0.2, p50=0.3, p75=0.4, p95=0.5, min=0.05, max=0.55)
    negatives = DistanceStats(label="neg", count=10, p5=0.45, p25=0.5, p50=0.55, p75=0.6, p95=0.65, min=0.4, max=0.7)

    # positives.p95 (0.5) >= negatives.p5 (0.45) -> no clean cutoff exists
    assert suggest_threshold(positives, negatives) is None


def test_suggest_threshold_returns_none_with_missing_stats():
    assert suggest_threshold(None, None) is None
