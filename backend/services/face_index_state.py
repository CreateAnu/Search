"""Repository for the face indexer's "already processed" checkpoint.

Encapsulates the state-file format so `face_services.py` never touches
JSON or disk paths directly, and so the persistence mechanism (a JSON
file today) can be swapped later without touching indexing logic.
"""
from __future__ import annotations

import json
from pathlib import Path
from typing import Set


class FaceIndexStateRepository:
    def __init__(self, state_file: Path):
        self._path = state_file

    def load(self) -> Set[str]:
        if not self._path.exists():
            return set()
        try:
            with self._path.open(encoding="utf-8") as f:
                return set(json.load(f))
        except (json.JSONDecodeError, OSError, TypeError):
            return set()

    def save(self, processed_file_ids: Set[str]) -> None:
        self._path.parent.mkdir(parents=True, exist_ok=True)
        self._path.write_text(json.dumps(sorted(processed_file_ids), indent=2), encoding="utf-8")
