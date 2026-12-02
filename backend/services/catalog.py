"""Incrementally-maintained, on-disk catalog of lightweight per-file records.

Why this exists (AGENTS.md Sec.4 / anti-pattern checklist — "A
full-collection scan (.get() with no where/ids) used to answer a 'list' or
'lookup' question that gets hit on every request"):

Before this module, `AlbumService.list_albums()`,
`DocLibraryService.list_folders()`/`list_all_documents()`,
`EventMatcher.known_folders()`, and `DocNameMatcher.known_files()` each
called `store.get(include=["metadatas"])` with no `where`/`ids` — fetching
every record in the collection — and did it on *every* text search, doc
search, and album/document-library page load. That was tolerable against
an embedded SQLite file; now that Chroma is a separate server reached over
HTTP, it's a real, avoidable network round-trip on every request.

A `RecordCatalog` is a small JSON file, one per dataset per modality
(`image_catalog.json`, `doc_catalog.json` — see DatasetContext in
dataset_registry.py / sync_dataset_registry.py), holding just the fields
those "list/lookup" questions need: file_id -> {filepath, filename,
folder_name, year, ...}. It's updated incrementally by
IndexingService/DocIndexingService right after the matching Chroma
upsert, and read straight off disk at request time.

Backward compatibility for datasets indexed before this fix existed: the
catalog file won't exist yet, so `EventMatcher`/`DocNameMatcher`/
`AlbumService`/`DocLibraryService` each fall back to a one-time scan of the
live store (the old behavior) *only* when the catalog file is missing,
then persist what they found — see `.exists()` and each class's
`_backfill_from_store()`. After that first read, it's a plain file read
from then on; no dataset needs to be manually re-indexed to pick this up.

This does NOT replace Chroma as the source of truth for anything
embedding/search-related — it only replaces the "full scan to answer a
listing question" access pattern. A scoped `where={"folder_name": ...}`
query (fetching one folder's actual records) is not this anti-pattern and
is untouched.
"""
from __future__ import annotations

import json
from collections import defaultdict
from pathlib import Path
from typing import Dict, Iterable, List


class RecordCatalog:
    """Keyed by an id chosen by the caller (image file_id, or document
    file_id — never a per-chunk id, so one document is one catalog record
    no matter how many chunks it was split into)."""

    def __init__(self, path: Path):
        self._path = path

    def exists(self) -> bool:
        return self._path.exists()

    def load(self) -> Dict[str, dict]:
        if not self._path.exists():
            return {}
        try:
            return json.loads(self._path.read_text(encoding="utf-8"))
        except (json.JSONDecodeError, OSError):
            return {}

    def upsert_many(self, records: Dict[str, dict]) -> None:
        """Merge `records` (id -> record dict) into the catalog and save.
        A no-op when `records` is empty, so a re-run over an
        already-fully-indexed folder (nothing new to add) doesn't rewrite
        an unchanged file, and a genuinely empty collection never creates
        a catalog file that would otherwise short-circuit future backfill
        attempts."""
        if not records:
            return
        existing = self.load()
        existing.update(records)
        self._save(existing)

    def remove_many(self, ids: Iterable[str]) -> None:
        existing = self.load()
        changed = False
        for record_id in ids:
            if existing.pop(record_id, None) is not None:
                changed = True
        if changed:
            self._save(existing)

    def folders(self) -> Dict[str, List[dict]]:
        """Every record grouped by its `folder_name`, each record annotated
        with `_id` (the catalog key) so callers can recover it."""
        groups: Dict[str, List[dict]] = defaultdict(list)
        for record_id, record in self.load().items():
            folder_name = record.get("folder_name")
            if folder_name:
                groups[folder_name].append({**record, "_id": record_id})
        return groups

    def known_folder_names(self) -> List[str]:
        return sorted(self.folders().keys())

    def _save(self, records: Dict[str, dict]) -> None:
        self._path.parent.mkdir(parents=True, exist_ok=True)
        self._path.write_text(json.dumps(records, indent=2), encoding="utf-8")
