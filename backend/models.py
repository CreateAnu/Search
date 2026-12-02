"""Immutable result types — re-exported at the top level because every
service does `from models import X`, not `from services.models import X`.

services/models.py is the actual source of truth for every dataclass here,
this module just re-exports them so those imports keep resolving.
"""
from __future__ import annotations

from services.models import (
    AlbumSummary,
    DocFolderSummary,
    DocHit,
    ImageHit,
    IndexStats,
    TextSearchResult,
)

__all__ = [
    "ImageHit",
    "DocHit",
    "IndexStats",
    "AlbumSummary",
    "TextSearchResult",
    "DocFolderSummary",
]
