"""Clustering abstraction for grouping face embeddings into identities.

Isolating this behind an interface means `face_services.py` asks for
"cluster these vectors" without knowing or caring that the current
implementation is scikit-learn's DBSCAN — a different algorithm (or a
fake that returns fixed labels, for tests) can be substituted with no
changes to the clustering service.
"""
from __future__ import annotations

from abc import ABC, abstractmethod
from typing import List

import numpy as np


class ClusteringAlgorithm(ABC):
    @abstractmethod
    def fit_predict(self, embeddings: np.ndarray) -> List[int]:
        """Return one cluster label per row of `embeddings`.

        A label of -1 means "noise" (does not belong to any cluster).
        """
        raise NotImplementedError


class DBSCANClusteringAlgorithm(ClusteringAlgorithm):
    """Density-based clustering over cosine distance between embeddings."""

    def __init__(self, eps: float, min_samples: int):
        self._eps = eps
        self._min_samples = min_samples

    def fit_predict(self, embeddings: np.ndarray) -> List[int]:
        from sklearn.cluster import DBSCAN

        model = DBSCAN(eps=self._eps, min_samples=self._min_samples, metric="cosine", n_jobs=-1)
        return model.fit_predict(embeddings).tolist()
