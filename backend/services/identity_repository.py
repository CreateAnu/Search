"""Repository for person identity records.

Encapsulates all file I/O and JSON parsing for the identities file so
callers work with a small, well-defined interface and never touch disk
paths or JSON directly. This also makes the identity source swappable
(e.g. to a real database later) without touching any calling code.
"""
from __future__ import annotations

import json
from pathlib import Path
from typing import Dict, Optional


class PersonIdentityRepository:
    def __init__(self, identities_file: Path):
        self._path = identities_file

    def load_all(self) -> Dict[str, dict]:
        if not self._path.exists():
            return {}
        try:
            with self._path.open(encoding="utf-8") as f:
                data = json.load(f)
            return {record["person_id"]: record for record in data if "person_id" in record}
        except (json.JSONDecodeError, OSError, KeyError, TypeError):
            return {}

    def load_named(self) -> Dict[str, str]:
        """Return {person_id: name} for persons that have a name set."""
        return {
            person_id: record["name"]
            for person_id, record in self.load_all().items()
            if record.get("name")
        }

    def get(self, person_id: str) -> Optional[dict]:
        return self.load_all().get(person_id)

    def set_name(self, person_id: str, name: str) -> None:
        identities = self.load_all()
        if person_id not in identities:
            raise KeyError(person_id)
        identities[person_id]["name"] = name
        self._save(identities)

    def save_all(self, records: list) -> None:
        """Overwrite the identities file with a freshly computed roster.

        Used after re-clustering. Callers are responsible for carrying
        forward any manually assigned names (see ``load_named``) before
        calling this, so a re-cluster never silently discards labels a
        person already typed in.
        """
        self._path.parent.mkdir(parents=True, exist_ok=True)
        self._path.write_text(json.dumps(records, indent=2), encoding="utf-8")

    def _save(self, identities: Dict[str, dict]) -> None:
        self._path.write_text(
            json.dumps(list(identities.values()), indent=2), encoding="utf-8"
        )
